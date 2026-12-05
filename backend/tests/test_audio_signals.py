# -*- coding: utf-8 -*-
"""Self-tests for audio_signals_draft.py. Run: python -m unittest -v
Pure-math tests need no ffmpeg; the one integration test skips if absent.
"""
import math
import os
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

from backend.services.studio import audio_signals as m


class TestSpikeMath(unittest.TestCase):
    def test_rolling_median_constant(self):
        self.assertEqual(list(m.rolling_median([1.0] * 10, 30)), [1.0] * 10)

    def test_spike_vs_rolling_median(self):
        loud = [1.0] * 30 + [3.0] + [1.0] * 9   # one loud second
        spike = m.compute_spike(loud, window=30)
        self.assertAlmostEqual(float(spike[30]), 3.0, places=6)
        self.assertAlmostEqual(float(spike[0]), 1.0, places=6)

    def test_spike_clipped_and_empty(self):
        spike = m.compute_spike([0.01] * 20 + [10.0], window=30)
        self.assertLessEqual(float(spike[-1]), 5.0)
        self.assertEqual(list(m.compute_spike([])), [])


class TestPcmAndEvidence(unittest.TestCase):
    def test_analyze_pcm_sine(self):
        sr = 16000
        t = np.arange(sr * 2) / sr
        pcm = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        out = m.analyze_pcm(pcm, sample_rate=sr)
        self.assertEqual(out["duration_s"], 2.0)
        self.assertEqual(len(out["loudness"]), 2)
        self.assertGreater(out["loudness"][0], 0.2)
        self.assertEqual(len(out["spike"]), 2)

    def test_evidence_quiet_then_loud(self):
        # 3s near-silence, then 4s loud sustained, then quiet.
        loud = [0.02, 0.02, 0.02, 0.5, 0.5, 0.5, 0.5, 0.02, 0.02, 0.02]
        ev = m.derive_evidence(loud, m.compute_spike(loud), burst=[0.0] * len(loud))
        by_kind = {d["kind"] for d in ev}
        self.assertIn("silence_to_peak", by_kind)
        self.assertIn("sustained_raised_voice", by_kind)
        self.assertIn("loudness_spike", by_kind)
        spike_ev = next(d for d in ev if d["kind"] == "loudness_spike")
        self.assertEqual((spike_ev["start_s"], spike_ev["end_s"]), (3.0, 7.0))
        self.assertIn("x rolling median", spike_ev["label"])

    def test_evidence_onset_burst(self):
        loud = [0.3] * 6
        ev = m.derive_evidence(loud, [1.0] * 6, burst=[0, 5, 6, 0, 0, 0])
        burst_ev = [d for d in ev if d["kind"] == "onset_burst"]
        self.assertTrue(burst_ev)
        self.assertEqual((burst_ev[0]["start_s"], burst_ev[0]["end_s"]), (1.0, 3.0))

    def test_evidence_low_dialogue_density(self):
        loud = [0.3] * 6
        ev = m.derive_evidence(loud, [1.0] * 6, dialogue_density_wps=[0.0, 0.0, 3.0, 3.0, 3.0, 3.0])
        self.assertTrue(any(d["kind"] == "low_dialogue_density" for d in ev))


class TestTranscriptAndScorecard(unittest.TestCase):
    TRANSCRIPT = {"segments": [
        {"start": 0.0, "end": 2.0, "text": "oh my god you will not believe this"},  # 8 words / 2s = 4 wps
        {"start": 2.0, "end": 4.0, "text": "and then it happened"},
    ]}

    def test_dialogue_density_and_keyword(self):
        self.assertAlmostEqual(m.dialogue_density(self.TRANSCRIPT, 0.0, 2.0), 4.0)
        self.assertGreaterEqual(m.keyword_hit("oh my god, no way"), 0.9)
        self.assertEqual(m.keyword_hit("the meeting is on tuesday"), 0.0)

    def test_scorecard_measured_only(self):
        # 10s video: quiet, then loud peak at 4-5s (whole-video p95 scale).
        signals = {"loudness": [0.05] * 4 + [0.9] + [0.1] * 5,
                   "spike": [1.0] * 10, "burst": [0.0] * 10}
        card = m.scorecard(signals, self.TRANSCRIPT, start_s=0.0, end_s=6.0)
        self.assertIn("energy", card)
        self.assertEqual(card["energy"], 100)          # peak == p95 here
        self.assertEqual(card["pace"], 100)            # 4 wps / 2.5 brisk, clamped
        self.assertNotIn("hook", card)                 # model score not supplied
        self.assertNotIn("moment", card)
        self.assertNotIn("look", card)                 # no vision judge supplied
        self.assertNotIn("\n", card["reason"])

    def test_scorecard_with_clip_dict_and_judge(self):
        card = m.scorecard(clip={
            "hook_score": 80, "viral_score": 70, "start_time": 0, "end_time": 30,
            "judge": {"first_second": 90, "payoff_visible": 60, "standalone": 30},
            "signals": {"audio_spike": 0.5}, "opening_density": 1.25})
        self.assertEqual(card["hook"], 80)
        self.assertEqual(card["moment"], 70)
        self.assertEqual(card["look"], 60)             # (90+60+30)/3
        self.assertEqual(card["energy"], 50)
        self.assertEqual(card["pace"], 50)             # 1.25 / 2.5 * 100

    def test_scorecard_nothing_measured(self):
        card = m.scorecard()
        for key in ("hook", "moment", "look", "energy", "pace"):
            self.assertNotIn(key, card)
        self.assertIn("No measured", card["reason"])


class TestFormatAndFailureSafety(unittest.TestCase):
    def test_format_evidence_lines(self):
        analysis = {"ok": True, "evidence": [
            {"start_s": 3.0, "end_s": 7.0, "kind": "loudness_spike",
             "label": "loudness spike 2.3x rolling median", "value": 2.3},
            {"start_s": 20.0, "end_s": 22.0, "kind": "onset_burst",
             "label": "onset-burst density 5 onsets/s", "value": 5.0}]}
        lines = m.format_evidence_lines(analysis, start_s=0.0, end_s=10.0)
        self.assertEqual(lines, ["[3.0-7.0s] loudness spike 2.3x rolling median"])
        self.assertEqual(len(m.format_evidence_lines(analysis, max_lines=1)), 1)

    def test_format_empty_and_failed(self):
        self.assertIn("no measured audio evidence",
                      m.format_evidence_lines({"ok": False, "evidence": []})[0])
        self.assertIn("no audio moment", m.format_evidence_lines({"ok": True, "evidence": []})[0])

    def test_analyze_audio_missing_file_never_raises(self):
        out = m.analyze_audio(os.path.join(tempfile.gettempdir(), "definitely-not-here-12345.mp4"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["evidence"], [])
        self.assertTrue(out["error"])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not on PATH")
class TestFfmpegIntegration(unittest.TestCase):
    def test_tone_silence_wav(self):
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            wav = os.path.join(tmp, "tone.wav")
            # 2s silence + 2s loud 440 Hz tone + 2s silence. Inputs are
            # trimmed to 2s each: lavfi sources are infinite by default,
            # so an untrimmed concat never reaches the tone.
            cmd = [ffmpeg, "-y", "-v", "error",
                   "-f", "lavfi", "-t", "2", "-i", "anullsrc=r=16000:cl=mono",
                   "-f", "lavfi", "-t", "2", "-i", "sine=frequency=440:sample_rate=16000",
                   "-f", "lavfi", "-t", "2", "-i", "anullsrc=r=16000:cl=mono",
                   "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", wav]
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out = m.analyze_audio(wav, ffmpeg_bin=ffmpeg)
        self.assertTrue(out["ok"], out.get("error"))
        self.assertGreaterEqual(out["duration_s"], 5.0)
        peak_sec = int(np.argmax(out["loudness"]))
        self.assertIn(peak_sec, (2, 3))  # loudest second is inside the tone
        self.assertGreater(out["loudness"][peak_sec], 10 * max(out["loudness"][0], 1e-9))
        self.assertTrue(m.format_evidence_lines(out))


if __name__ == "__main__":
    unittest.main(verbosity=2)
