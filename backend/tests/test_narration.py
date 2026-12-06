"""Narration: window grouping, budgets, script fallback, timeline assembly."""
import shutil
import wave
from pathlib import Path

from backend.services import narration as narr


def _entries(*rows):
    return [{"start_time": s, "end_time": e, "text": t} for s, e, t in rows]


def test_build_windows_splits_on_long_pauses_and_is_contiguous():
    windows = narr.build_windows(
        _entries((0.0, 2.0, "hello there"), (2.5, 4.0, "general kenobi"), (10.0, 13.0, "later part")),
        clip_start=0.0, clip_end=15.0)
    assert len(windows) == 2
    assert windows[0].start == 0.0 and windows[0].end == 10.0
    assert windows[1].start == 10.0 and windows[1].end == 15.0
    assert [s["text"] for s in windows[0].src] == ["hello there", "general kenobi"]


def test_window_budget_en_and_zh():
    w_en = narr.NarrationWindow(win=0, start=0.0, end=6.0, src=[{"id": 0, "text": "x"}])
    assert narr.window_budget(w_en, "explainer", "en") == 13
    assert narr.window_budget(w_en, "explainer", "zh") == 17


def test_generate_script_falls_back_to_source_when_llm_fails(monkeypatch):
    import backend.services.studio.intelligence as intel

    def boom(prompt, data):
        raise RuntimeError("llm down")

    monkeypatch.setattr(intel, "text_json", boom)
    windows = narr.build_windows(_entries((0.0, 3.0, "the cat sat down today fine")), 0.0, 3.0)
    warnings: list[str] = []
    segments = narr.generate_script(windows, tone="explainer", language="en", warnings=warnings)
    assert segments and segments[0]["text"] == "the cat sat down today fine"
    assert warnings


class FakeEngine:
    name = "fake"

    def synthesize(self, text, voice=None, speed=1.0, lang=None):
        import io

        dur = max(0.3, len(text) / 15.0) / float(speed or 1.0)
        frames = b"\x00\x00" * int(dur * 22050)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(frames)
        words = [(w, i * dur / max(1, len(text.split())), (i + 1) * dur / max(1, len(text.split())))
                 for i, w in enumerate(text.split())]
        return buf.getvalue(), words


def test_prepare_narration_builds_timeline_and_captions(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required for narration assembly test"
    plan = narr.prepare_narration(
        entries=_entries((0.0, 3.0, "cats sleep a lot every day now"), (5.0, 8.0, "dogs bark loudly outside")),
        clip_start=0.0, clip_end=8.0, ffmpeg=ffmpeg, workdir=tmp_path / "narr",
        engine=FakeEngine(), tone="explainer", language="en")
    assert Path(plan["timeline_wav"]).is_file()
    assert abs(narr._wav_duration(Path(plan["timeline_wav"])) - 8.0) < 0.6
    assert plan["caption_entries"]
    assert plan["caption_entries"][0]["start_time"].startswith("00:00:00")


def test_qwen_clone_engine_posts_text_and_speed(monkeypatch):
    seen = {}

    class Resp:
        status_code = 200
        content = b"RIFFfake"

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        return Resp()

    monkeypatch.setattr("requests.post", fake_post)
    engine = narr.QwenCloneEngine("http://127.0.0.1:5003")
    data, timings = engine.synthesize("hello world", speed=1.1)
    assert data == b"RIFFfake" and timings == []
    assert seen["url"].endswith("/cosy") and seen["json"] == {"text": "hello world", "speed": 1.1}
