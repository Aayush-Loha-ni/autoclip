"""Audit wave 2 (pipeline data safety): cross-process lock, step6 exact paths,
corrupt SRT chunk, fallback slicer oversize, proofread batching, recovery dedupe."""
from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


def _srt_text(count, text_of):
    lines = []
    for i in range(count):
        start, end = i * 3.0, i * 3.0 + 2.8
        def ts(sec):
            return f"00:{int(sec // 60):02d}:{int(sec % 60):02d},{int(round((sec % 1) * 1000)):03d}"
        lines.append(f"{i + 1}\n{ts(start)} --> {ts(end)}\n{text_of(i)}\n")
    return "\n".join(lines)


# ---------------------------------------------------------------- 1. cross-process lock ---
def test_pipeline_cross_process_lock_skips_without_running(tmp_path, monkeypatch):
    from backend.core import database, file_lock
    from backend.models.base import Base
    from backend.models.project import Project, ProjectStatus
    from backend.pipeline import runner
    from backend.services.studio import store

    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)

    @contextmanager
    def _scope():
        session = sessions()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    monkeypatch.setattr(runner, "session_scope", _scope)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    runner.reset_runner_for_tests()
    with sessions() as db:
        db.add(Project(id="p-lock", name="lock", status=ProjectStatus.PENDING))
        db.commit()

    ran = []

    class Adapter:
        async def process_project_sync(self, video, srt, clips_only=False, **_kw):
            ran.append(1)
            return {"status": "succeeded", "result": {}}

    monkeypatch.setattr(
        "backend.services.simple_pipeline_adapter.create_simple_pipeline_adapter",
        lambda *a: Adapter(),
    )

    handle = file_lock.acquire(store._pipeline_lock_path("p-lock"), timeout=0)
    try:
        result = runner.process_video_pipeline(
            project_id="p-lock", input_video_path="x.mp4"
        )
    finally:
        file_lock.release(handle)
    assert result["success"] is False and result["skipped"] is True
    assert result["project_id"] == "p-lock"
    assert ran == []

    # After the external holder releases, the same pipeline runs and frees the lock.
    result2 = runner.process_video_pipeline(
        project_id="p-lock", input_video_path="x.mp4"
    )
    assert result2["success"] is True
    assert ran == [1]
    runner.reset_runner_for_tests()
    engine.dispose()


def test_project_lock_not_blocked_by_held_pipeline_lock(tmp_path, monkeypatch):
    from backend.core import file_lock
    from backend.services.studio import store

    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))
    handle = file_lock.acquire(store._pipeline_lock_path("p-free"), timeout=0)
    try:
        lock = store.project_lock("p-free")
        assert lock.acquire(blocking=False) is True
        try:
            assert store._pipeline_lock_path("p-free").name == "p-free.pipeline.lock"
            assert store._project_lock_path("p-free").name == "p-free.lock"
        finally:
            lock.release()
    finally:
        file_lock.release(handle)


# ---------------------------------------------------------------- 2. step6 collections ---
def _vp(tmp_path):
    from backend.utils.video_processor import VideoProcessor

    clips_dir = tmp_path / "clips"
    coll_dir = tmp_path / "collections"
    clips_dir.mkdir(parents=True, exist_ok=True)
    coll_dir.mkdir(parents=True, exist_ok=True)
    return VideoProcessor(clips_dir=str(clips_dir), collections_dir=str(coll_dir)), clips_dir, coll_dir


def test_step6_collections_use_exact_map_not_stale_glob(tmp_path, monkeypatch):
    from backend.utils.video_processor import VideoProcessor

    vp, clips_dir, _coll_dir = _vp(tmp_path)
    exact1 = clips_dir / "1_exact.mp4"
    exact1.write_bytes(b"exact1")
    exact2 = clips_dir / "2_exact.mp4"
    exact2.write_bytes(b"exact2")
    stale = clips_dir / "1_stale.mp4"
    stale.write_bytes(b"stale")

    captured = {}

    def fake_create(clips_list, output_path):
        captured["clips"] = list(clips_list)
        captured["out"] = output_path
        return True

    monkeypatch.setattr(VideoProcessor, "create_collection", fake_create)
    monkeypatch.setattr(VideoProcessor, "extract_thumbnail", lambda *a, **k: True)

    result = vp.create_collections_from_metadata(
        [{"id": "c1", "collection_title": "My Coll", "clip_ids": ["1", "2"]}],
        {"1": exact1, "2": exact2},
    )
    assert captured["clips"] == [exact1, exact2]
    assert stale not in captured["clips"]
    assert Path(result[0]["video_path"]).name == "c1_My Coll.mp4"


def test_step6_video_generator_threads_exact_clip_map(tmp_path, monkeypatch):
    from backend.pipeline.step6_video import VideoGenerator
    from backend.utils.video_processor import VideoProcessor

    clips_dir = tmp_path / "clips"
    coll_dir = tmp_path / "collections"
    clips_dir.mkdir(parents=True)
    (clips_dir / "1_stale.mp4").write_bytes(b"stale")
    gen = VideoGenerator(clips_dir=str(clips_dir), collections_dir=str(coll_dir))

    def fake_extract(input_video, output_path, start, end):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"real")
        return True

    captured = {}
    monkeypatch.setattr(VideoProcessor, "extract_clip", fake_extract)
    monkeypatch.setattr(
        VideoProcessor,
        "create_collection",
        lambda clips, out: captured.update(clips=list(clips)) or True,
    )
    monkeypatch.setattr(VideoProcessor, "extract_thumbnail", lambda *a, **k: True)

    clips = gen.generate_clips(
        [{"id": "1", "generated_title": "real", "start_time": 0.0, "end_time": 5.0}],
        tmp_path / "in.mp4",
    )
    assert clips == [clips_dir / "1_real.mp4"]
    gen.generate_collections([{"id": "c1", "collection_title": "T", "clip_ids": ["1"]}])
    assert captured["clips"] == [clips_dir / "1_real.mp4"]


def test_step6_fresh_generator_collections_fall_back_to_glob(tmp_path, monkeypatch):
    from backend.pipeline.step6_video import VideoGenerator
    from backend.utils.video_processor import VideoProcessor

    clips_dir = tmp_path / "clips"
    coll_dir = tmp_path / "collections"
    clips_dir.mkdir(parents=True)
    stale = clips_dir / "1_stale.mp4"
    stale.write_bytes(b"stale")
    gen = VideoGenerator(clips_dir=str(clips_dir), collections_dir=str(coll_dir))
    assert gen.clip_paths_by_id is None
    captured = {}
    monkeypatch.setattr(
        VideoProcessor, "create_collection",
        lambda clips, out: captured.update(clips=list(clips)) or True,
    )
    monkeypatch.setattr(VideoProcessor, "extract_thumbnail", lambda *a, **k: True)
    gen.generate_collections([{"id": "c1", "collection_title": "T", "clip_ids": ["1"]}])
    assert captured["clips"] == [stale]


def test_step6_collection_titles_sanitizing_identical_stay_distinct(tmp_path, monkeypatch):
    from backend.utils.video_processor import VideoProcessor

    vp, clips_dir, _coll_dir = _vp(tmp_path)
    clip = clips_dir / "1_one.mp4"
    clip.write_bytes(b"x")
    outs = []
    monkeypatch.setattr(
        VideoProcessor, "create_collection", lambda clips, out: outs.append(out) or True
    )
    monkeypatch.setattr(VideoProcessor, "extract_thumbnail", lambda *a, **k: True)

    result = vp.create_collections_from_metadata(
        [
            {"id": "col1", "collection_title": "A/B", "clip_ids": ["1"]},
            {"id": "col2", "collection_title": "A:B", "clip_ids": ["1"]},
        ],
        {"1": clip},
    )
    names = [Path(r["video_path"]).name for r in result]
    assert names == ["col1_A_B.mp4", "col2_A_B.mp4"]
    assert len({str(o) for o in outs}) == 2


def test_create_collection_concat_list_unique_per_run(tmp_path, monkeypatch):
    from backend.utils.video_processor import VideoProcessor

    a = tmp_path / "a.mp4"
    b = tmp_path / "b.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    seen = []

    def fake_run(cmd, **_kw):
        seen.append(Path(cmd[cmd.index("-i") + 1]))
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("backend.utils.video_processor.get_ffmpeg_path", lambda: "ffmpeg")

    assert VideoProcessor.create_collection([a, b], tmp_path / "o1.mp4")
    assert VideoProcessor.create_collection([a, b], tmp_path / "o2.mp4")
    assert seen[0].name != "concat_list.txt"
    assert seen[0].name != seen[1].name
    assert not seen[0].exists() and not seen[1].exists()


# ---------------------------------------------------------------- 3. corrupt chunk ---
def test_corrupt_srt_chunk_raises_naming_file(tmp_path):
    from backend.pipeline.quality import load_srt_chunks

    chunks_dir = tmp_path / "step1_srt_chunks"
    chunks_dir.mkdir(parents=True)
    good = {"start_time": "00:00:00,000", "end_time": "00:00:30,000", "text": "ok"}
    (chunks_dir / "manifest.json").write_text(
        json.dumps(["chunk_1.json", "chunk_2.json"]), encoding="utf-8"
    )
    (chunks_dir / "chunk_1.json").write_text("{corrupt", encoding="utf-8")
    (chunks_dir / "chunk_2.json").write_text(json.dumps([good]), encoding="utf-8")
    with pytest.raises(ValueError, match="chunk_1"):
        load_srt_chunks(tmp_path)


def test_corrupt_manifest_raises_naming_manifest(tmp_path):
    from backend.pipeline.quality import load_srt_chunks

    chunks_dir = tmp_path / "step1_srt_chunks"
    chunks_dir.mkdir(parents=True)
    (chunks_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest"):
        load_srt_chunks(tmp_path)


def test_stale_chunk_outside_manifest_still_ignored(tmp_path):
    from backend.pipeline.quality import load_srt_chunks

    chunks_dir = tmp_path / "step1_srt_chunks"
    chunks_dir.mkdir(parents=True)
    good = {"start_time": "00:00:00,000", "end_time": "00:00:30,000", "text": "ok"}
    (chunks_dir / "manifest.json").write_text(json.dumps(["chunk_2.json"]), encoding="utf-8")
    (chunks_dir / "chunk_1.json").write_text("{corrupt stale", encoding="utf-8")
    (chunks_dir / "chunk_2.json").write_text(json.dumps([good]), encoding="utf-8")
    assert load_srt_chunks(tmp_path) == [good]


# ---------------------------------------------------------------- 4. fallback slicer ---
def test_fallback_slicer_never_emits_whole_oversized_input(monkeypatch):
    from backend.pipeline import local_fallback_slicer
    from backend.pipeline.quality import DurationProfile, to_seconds, to_srt_time

    monkeypatch.setattr(local_fallback_slicer, "_probe_audio_rms_timeline", lambda _v: [])
    # 40 rows, 5.7s spoken each + 0.2s gaps (2.0s pauses after rows 15/30) = 239.4s total.
    entries = []
    t = 0.0
    for i in range(40):
        entries.append(
            {
                "index": i + 1,
                "start_time": to_srt_time(t),
                "end_time": to_srt_time(t + 5.7),
                "text": f"今天分享第 {i + 1} 个实用技巧。",
            }
        )
        t += 5.7 + (2.0 if i in (14, 29) else 0.2)
    assert abs(to_seconds(entries[-1]["end_time"]) - 239.4) < 0.01
    profile = DurationProfile(
        tier="medium", total_sec=239.4, min_clip_sec=45,
        target_clip_sec=(60, 180), max_clip_sec=300,
        topics_hint=(4, 10), min_keep=3, max_clips=10,
    )
    clips = local_fallback_slicer.slice_locally(entries, video_path=None, profile=profile)
    durations = [
        to_seconds(c["end_time"]) - to_seconds(c["start_time"]) for c in clips
    ]
    assert len(clips) >= 2
    assert all(d <= 180.5 for d in durations)
    assert not any(abs(d - 239.4) < 1.0 for d in durations)


# ---------------------------------------------------------------- 5. proofread batching ---
def _first_cue_fixer(calls):
    def fake(prompt):
        calls.append(prompt)
        lines = {}
        for line in prompt.splitlines():
            m = re.match(r"^(\d+): (.*)$", line)
            if m:
                lines[int(m.group(1))] = m.group(2)
        first = min(lines)
        return json.dumps({"corrections": {str(first): lines[first] + " fixed"}})

    return fake


def test_proofread_batches_over_200_cues_and_merges(tmp_path):
    from backend.services.studio.automotion._asr_helpers import proofread_srt_in_place

    path = tmp_path / "in.srt"
    path.write_text(_srt_text(250, lambda i: f"original cue text {i + 1}"), encoding="utf-8")
    calls = []
    report = proofread_srt_in_place(path, llm_call=_first_cue_fixer(calls))
    assert len(calls) >= 2
    assert report["applied"][1]["after"].endswith("fixed")
    assert report["applied"][201]["after"].endswith("fixed")
    assert report["changed_count"] == 2
    assert path.read_text(encoding="utf-8").count(" fixed") == 2


def test_proofread_batches_by_chars(tmp_path):
    from backend.services.studio.automotion._asr_helpers import proofread_srt_in_place

    path = tmp_path / "in.srt"
    path.write_text(_srt_text(20, lambda i: ("word " * 200).strip()), encoding="utf-8")
    calls = []
    report = proofread_srt_in_place(path, llm_call=_first_cue_fixer(calls))
    assert len(calls) >= 3
    assert report["changed_count"] >= 3


def test_proofread_partial_later_batch_invalid_keeps_earlier(tmp_path):
    from backend.services.studio.automotion._asr_helpers import proofread_srt_in_place

    path = tmp_path / "in.srt"
    path.write_text(_srt_text(250, lambda i: f"original cue text {i + 1}"), encoding="utf-8")
    calls = {"n": 0}

    def flaky(prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"corrections": {"1": "original cue text 1 fixed"}})
        return "definitely not json"

    report = proofread_srt_in_place(path, llm_call=flaky)
    assert report["error"] == "invalid_json_response"
    assert report["applied"][1]["after"].endswith("fixed")
    assert report["changed_count"] == 1
    assert "original cue text 1 fixed" in path.read_text(encoding="utf-8")


def test_proofread_reraises_job_duration_exceeded(tmp_path):
    from backend.core.job_budget import JobDurationExceeded
    from backend.services.studio.automotion._asr_helpers import proofread_srt_in_place

    path = tmp_path / "in.srt"
    path.write_text(_srt_text(3, lambda i: f"original cue text {i}"), encoding="utf-8")

    def boom(_prompt):
        raise JobDurationExceeded()

    with pytest.raises(JobDurationExceeded):
        proofread_srt_in_place(path, llm_call=boom)


def test_proofread_reraises_project_deleted(tmp_path):
    from backend.core.project_cancellation import ProjectDeleted
    from backend.services.studio.automotion._asr_helpers import proofread_srt_in_place

    path = tmp_path / "in.srt"
    path.write_text(_srt_text(3, lambda i: f"original cue text {i}"), encoding="utf-8")

    def boom(_prompt):
        raise ProjectDeleted("p1")

    with pytest.raises(ProjectDeleted):
        proofread_srt_in_place(path, llm_call=boom)


# ---------------------------------------------------------------- 6. recovery dedupe ---
def test_crash_recovery_release_deduped_per_dead_instance(monkeypatch):
    from backend.services.studio import shutdown_marker, store

    reports = []
    releases = []
    monkeypatch.setattr(
        store, "_report_crash_recovery", lambda inst, data: reports.append((inst, data["n"]))
    )
    monkeypatch.setattr(shutdown_marker, "release", lambda inst: releases.append(inst))

    dead_a, dead_b = "a" * 32, "b" * 32
    for n, inst in enumerate([dead_a, dead_a, dead_a, dead_b, dead_a]):
        store._defer_crash_recovery(inst, {"n": n})

    store._deliver_deferred_crash_recoveries()
    # One release (=> one reference_index scan) per distinct dead instance, in order.
    assert releases == [dead_a, dead_b]
    # Every project still gets its delivery, grouped by instance.
    assert reports == [(dead_a, 0), (dead_a, 1), (dead_a, 2), (dead_a, 4), (dead_b, 3)]

    # Queue is drained: a second delivery is a no-op.
    store._deliver_deferred_crash_recoveries()
    assert releases == [dead_a, dead_b]
