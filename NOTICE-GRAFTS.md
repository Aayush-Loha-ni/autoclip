# Graft attributions

This fork's backend is based on AutoClip 1.6.8 (MIT — see `LICENSE`).

Added code, adapted from other open-source projects (full notices are also
in each file's header):

- `backend/services/youtube_publisher.py`, `backend/services/youtube_stats.py`,
  `backend/services/youtube_performance.py`
  Adapted from **ClipMint** (kleZ799/clipmint), MIT.
  Copyright (c) 2024 Anil Chandra Naidu Matcha; Copyright (c) 2026 Parth Bhadana.
  YouTube upload core, stats fetching, and performance/weight analysis.

- `backend/services/studio/audio_signals.py`
  Adapted from **Clips Kitty / clips-studio** (ColinGPT9/clips-studio)
  `analysis/audio_features.py` at commit `fb6b257` (2026-12-05, Apache-2.0
  — ColinGPT9's own code only; no ultralytics/YOLO code or weights included;
  license text: https://www.apache.org/licenses/LICENSE-2.0)
  and **ClipMint** `signals.py` / `scorecard.py` (MIT, copyrights above).
  Per-second audio measurement, moment evidence, and the measured-parts
  scorecard.

- `backend/services/youtube_publish_service.py` and the YouTube routes in
  `backend/api/v1/publish.py`, plus the audio-evidence hook in
  `backend/pipeline/step3_scoring.py`: original glue code for this fork (MIT).

No third-party Google API credentials are included in this fork. ClipMint's
release-injected client, AGPL components (NeonClipping, HotClip), and
SupoClip's noncommercial-licensed code were intentionally not used.
