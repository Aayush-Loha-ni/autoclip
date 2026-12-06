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

    def direct_boom(prompt, data):
        raise RuntimeError("direct down")

    monkeypatch.setattr(narr, "_direct_llm_json", direct_boom)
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


def test_prepare_narration_with_initial_pad(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    plan = narr.prepare_narration(
        entries=_entries((3.0, 6.0, "cats sleep a lot every day now")),
        clip_start=0.0, clip_end=8.0, ffmpeg=ffmpeg, workdir=tmp_path / "narr",
        engine=FakeEngine(), tone="explainer", language="en")
    assert abs(narr._wav_duration(Path(plan["timeline_wav"])) - 8.0) < 0.6
    assert plan["caption_entries"][0]["start_time"].startswith("00:00:03")


def test_kokoro_timing_dataclass_parses():
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Timing:
        phoneme: str
        start: float
        end: float

    class FakeModel:
        def create_timed(self, text, voice=None, lang=None, speed=1.0):
            return ([0.0] * 2400, 24000, [Timing("hello ", 0.0, 0.5), Timing("world", 0.5, 1.0)])

        def create(self, *a, **kw):
            raise AssertionError("create() must not be called when timed works")

    engine = narr.KokoroEngine()
    engine._model = FakeModel()
    _data, timings = engine.synthesize("hello world", voice="af_heart")
    assert timings == [("hello", 0.0, 0.5), ("world", 0.5, 1.0)]


def test_kokoro_rejects_zh_voice_with_english_bundle():
    engine = narr.KokoroEngine()
    engine._model = object()
    try:
        engine.synthesize("hi", voice="zf_xiaobei")
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert "English" in str(exc)


def test_numbers_normalize_reformats():
    assert narr._numbers("50 percent") == narr._numbers("50%")
    assert narr._numbers("100.") == narr._numbers("100")
    assert narr._numbers("Jan 2, 2026") == narr._numbers("2026-01-02")
    assert narr._numbers("1,000 dollars") == narr._numbers("1000")


def test_get_engine_unknown_raises():
    try:
        narr.get_engine("bogus-engine")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_qwen_clone_rejects_non_wav(monkeypatch):
    class Resp:
        status_code = 200
        content = b"<html>not audio</html>"

    monkeypatch.setattr("requests.post", lambda url, json=None, timeout=None: Resp())
    try:
        narr.QwenCloneEngine().synthesize("hello")
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert "non-WAV" in str(exc)


def test_detect_language_japanese():
    windows = narr.build_windows(
        _entries((0.0, 3.0, "これはテストです。日本語のテキストです")), 0.0, 3.0)
    assert narr.detect_language(windows) == "ja"


def test_mix_narration_with_no_source_audio(tmp_path):
    import io
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    video = tmp_path / "silent.mp4"
    subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=128x64:rate=10",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
                   capture_output=True, check=True, timeout=120)
    timeline = tmp_path / "timeline.wav"
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(22050)
        wf.writeframes(b"\x10\x10" * 22050)
    timeline.write_bytes(buf.getvalue())
    assert narr.mix_narration(ffmpeg, video, timeline, 2.0) is True
    assert video.stat().st_size > 0


def test_edge_rate_conversion():
    assert narr._edge_rate(1.0) == "+0%"
    assert narr._edge_rate(1.2) == "+20%"
    assert narr._edge_rate(0.85) == "-15%"
    assert narr._edge_rate(0) == "+0%"
    assert narr._edge_rate(float("nan")) == "+0%"


def test_edge_voice_id_normalizes_display_and_other_engine_voices():
    assert narr._edge_voice_id("en-US-AriaNeural-Female") == "en-US-AriaNeural"
    assert narr._edge_voice_id("zh-CN-XiaoxiaoNeural") == "zh-CN-XiaoxiaoNeural"
    assert narr._edge_voice_id("af_heart") == narr.DEFAULT_EDGE_VOICE
    assert narr._edge_voice_id(None) == narr.DEFAULT_EDGE_VOICE


def test_get_engine_edge_and_settings_accept_edge():
    from backend.services.output_narration import NarrationSettings

    assert isinstance(narr.get_engine("edge"), narr.EdgeTTSEngine)
    assert isinstance(narr.get_engine("edge_tts"), narr.EdgeTTSEngine)
    assert NarrationSettings(engine="edge").engine == "edge"


class _FakeEdgeCommunicate:
    calls: list[dict] = []
    failures_left = 0

    def __init__(self, text, voice=None, rate=None, boundary=None):
        self.text, self.voice, self.rate, self.boundary = text, voice, rate, boundary
        _FakeEdgeCommunicate.calls.append(
            {"text": text, "voice": voice, "rate": rate, "boundary": boundary})

    async def stream(self):
        if _FakeEdgeCommunicate.failures_left > 0:
            _FakeEdgeCommunicate.failures_left -= 1
            raise RuntimeError("edge hiccup")
        yield {"type": "audio", "data": b"fake-mp3-bytes"}
        yield {"type": "WordBoundary", "offset": 0, "duration": 5000000, "text": "hello "}
        yield {"type": "WordBoundary", "offset": 5000000, "duration": 5000000, "text": "world"}


def _install_fake_edge_tts(monkeypatch, failures=0):
    import sys
    import types

    fake = types.ModuleType("edge_tts")
    fake.Communicate = _FakeEdgeCommunicate
    _FakeEdgeCommunicate.calls = []
    _FakeEdgeCommunicate.failures_left = failures
    monkeypatch.setitem(sys.modules, "edge_tts", fake)


def test_edge_engine_streams_audio_and_word_timings(monkeypatch):
    _install_fake_edge_tts(monkeypatch)
    audio, timings = narr.EdgeTTSEngine().synthesize(
        "hello world \U0001F600", voice="af_heart", speed=1.2)
    assert audio == b"fake-mp3-bytes"
    assert timings == [("hello", 0.0, 0.5), ("world", 0.5, 1.0)]
    call = _FakeEdgeCommunicate.calls[0]
    assert call["voice"] == narr.DEFAULT_EDGE_VOICE  # Kokoro voice fell back
    assert call["rate"] == "+20%" and call["boundary"] == "WordBoundary"
    assert "\U0001F600" not in call["text"]  # emoji stripped before synthesis


def test_edge_engine_retries_then_succeeds(monkeypatch):
    _install_fake_edge_tts(monkeypatch, failures=2)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    audio, _timings = narr.EdgeTTSEngine().synthesize("hello world")
    assert audio == b"fake-mp3-bytes"
    assert len(_FakeEdgeCommunicate.calls) == 3


def test_prepare_narration_transcodes_mp3_engine_output(tmp_path):
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    mp3 = tmp_path / "tone.mp3"
    proc = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:a", "libmp3lame", str(mp3)],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-300:]
    mp3_bytes = mp3.read_bytes()

    class Mp3Engine:
        name = "fake-mp3"

        def synthesize(self, text, voice=None, speed=1.0, lang=None):
            return mp3_bytes, []

    plan = narr.prepare_narration(
        entries=_entries((0.0, 3.0, "cats sleep a lot every day now")),
        clip_start=0.0, clip_end=3.0, ffmpeg=ffmpeg, workdir=tmp_path / "narr-mp3",
        engine=Mp3Engine(), tone="explainer", language="en")
    assert Path(plan["timeline_wav"]).is_file()
    assert abs(narr._wav_duration(Path(plan["timeline_wav"])) - 3.0) < 0.6
    assert plan["caption_entries"]


def test_qwen_clone_engine_posts_text_and_speed(monkeypatch):
    seen = {}

    class Resp:
        status_code = 200
        content = b"RIFF\x24\x00\x00\x00WAVEfmt fake"

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        return Resp()

    monkeypatch.setattr("requests.post", fake_post)
    engine = narr.QwenCloneEngine("http://127.0.0.1:5003")
    data, timings = engine.synthesize("hello world", speed=1.1)
    assert data == b"RIFF\x24\x00\x00\x00WAVEfmt fake" and timings == []
    assert seen["url"].endswith("/cosy") and seen["json"] == {"text": "hello world", "speed": 1.1}
