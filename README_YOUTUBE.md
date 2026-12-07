# AutoClip + YouTube upload fork — what this is

Plain-English summary: this folder is a working copy of your AutoClip 1.6.8
backend with three additions grafted in from other open-source clipping
projects. Your installed AutoClip app was not modified.

## What's new

1. **Direct YouTube upload** — AutoClip can now connect to your own YouTube
   channel (Google sign-in in your browser; the app never sees your password)
   and upload a finished clip straight to YouTube, including scheduled
   ("publish later") uploads. No Upload-Post subscription needed.
2. **Smarter clip picking** — before your AI model scores a moment, the app
   measures the sound itself (loud moments, sudden spikes, talking density)
   and hands those measurements to the model as evidence. Clips also get a
   simple report card (hook / highlight / energy / pace).
3. **Learn from your views** — after uploading, the app can fetch how many
   views your clips got and suggest scoring tweaks based on what actually
   performed well. It only suggests; nothing changes automatically.
   (Currently available through the backend stats endpoint; no dedicated
   screen yet.) The YouTube card can also list all published video links
   in one batch (from app history, optionally merged with the channel's
   current uploads) and copy them to the clipboard.

4. **Karaoke captions, built in** — every standard export now burns
   word-by-word captions into the picture: bundled Montserrat ExtraBold
   (~80px on a 1080×1920 Short), white phrase text with the spoken word
   highlighted yellow, sitting in YouTube's safe band above the UI. No
   settings page to configure — it is simply the export look. Studio
   template renders keep their own designed captions.
5. **AI-chosen narration** — turn narration on (under the editing-style
   picker, or Settings → Application) and the local AI decides per clip
   whether voice-over helps; dense dialogue and punchline timing are
   skipped automatically. Engines: Kokoro, Edge TTS, or your own local
   voice-clone server. The per-clip Publish page can still force it on
   or off. If you publish a narrated clip, set YouTube Studio's
   "Altered content" AI disclosure.

## Before first use: your own free Google connection

YouTube requires every app to identify itself with a free "client" key that
you create yourself (about 10 minutes, once):

1. Go to Google Cloud Console → create a project.
2. Enable **YouTube Data API v3**.
3. Create credentials → **OAuth client ID → Desktop app**, download the JSON.
4. In AutoClip's YouTube settings, paste that JSON and click **Connect
   YouTube**, sign in with Google, and press **Publish app** in the consent
   screen so the sign-in doesn't expire every week.
5. Do one private (unlisted) test upload first and check it in YouTube Studio.

There is a limit of about 100 uploads per day per Google project — plenty for
a personal channel.

## Status (honest)

- Backend code for all three additions is in place and covered by 42
  automated tests (all passing, using fake YouTube responses — no real
  upload was made to your channel).
- Karaoke captions and AI-chosen narration (items 4–5) are in place and
  covered by backend tests in `backend/tests/test_publish_export.py` and
  `backend/tests/test_narration.py`. Like the YouTube button, they reach
  the installed app after the next packaged build.
- The **Connect YouTube button is built** (Publish Settings → YouTube card,
  plus a "Post to YouTube" button on the publish page). The desktop
  installer is not rebuilt yet, so the button appears after the next
  packaged build — or immediately when running the frontend from source.
  The connection/publish functions behind it are the same tested backend.
- The sound-measuring part needs the `numpy` library when the app is next
  packaged. Until then it quietly skips itself and scoring works as before.
- Run the fork's backend from this folder to use the new endpoints today
  (see your existing AutoClip developer/run notes); your installed app
  stays untouched.

## Credits / licenses

- Base: AutoClip (MIT).
- YouTube upload + stats + scoring-weights code: adapted from ClipMint (MIT).
- Audio measurement code: adapted from Clips Kitty (Apache-2.0, from the
  2026-12-05 license change, commit fb6b257) and ClipMint (MIT).
- Details and copyright notices are in the header of each added file and in
  `NOTICE-GRAFTS.md`. No Google credentials from any project were copied —
  you use your own.
