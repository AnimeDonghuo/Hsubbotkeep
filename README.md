# Hsubbotkeep — Hardsub Telegram Bot

Hardsub (burn-in) subtitles bot built for **Botkeep free hosting** — no Docker,
plain Python. Uses **cbgram** (MTProto) so files up to 500 MB download/upload
fast, bypassing the 50 MB official Bot API limit.

## How it works for users

1. Send a **video** (max 500 MB — set via `MAX_INPUT_MB`)
2. Send the **.srt / .ass / .vtt** subtitle file
3. Bot replies with a **temporary preview link** showing your real video with
   the subtitle overlaid live. Drag:
   - **⬆⬇ Position slider** — distance of the subtitle from the bottom
   - **🔠 Font size slider** — overrides the size stored in the subtitle file.
     ASS files keep their own font family/style/colours; only size + position
     are overridden. SRT/VTT use your `/settings` font.
4. Press **✅ OK** → the link **expires instantly** and encoding starts in
   Telegram with live progress bars: 📥 download → 🔥 hardsub → 📤 upload.

The preview only loads a **10-second clip** (from the first subtitle if the first cue
starts after 10s; for ASS files the sliders start at the ASS style's own size/position), remuxed/transcoded to a browser-ready MP4 — so it loads fast even
for MKV/HEVC files. The actual burn always uses your original full file. Encode
progress uses ffmpeg `-progress` blocks (live % that actually moves). Output videos are
sent with a real thumbnail, correct duration/resolution metadata, and your `/name` filename.

**Auto quality:** the bot probes every video (resolution, codec, bitrate,
duration) and picks the best output without damaging quality — never upscales,
1080p→720p in auto mode (crisp, ~2.5× faster, much smaller), CRF matched to the
source bitrate so lightly-compressed sources don't balloon in size.

**One job at a time.** Everything is queued behind a single lock (plus a disk
guard and 1-thread encode), so the Botkeep Founder plan (1.5 vCore / 2 GB RAM /
2 GB disk) can't be overloaded. Extra users get a queue position and are told
when it's their turn.

## Commands

| Command | What it does |
|---|---|
| `/start`, `/help` | Instructions |
| `/settings` (alias `/setting`) | Per-user quality (auto/high/fast), encoder preset, default font size, default position, SRT font — saved across restarts |
| `/name <text>` | Set output filename — same field also exists on the preview site (extension not needed, `.mp4` added automatically; `/name default` resets) |
| `/status` (alias `/queue`) | Your queue position / bot status |
| `/cancel` | Cancel your job or queue spot |
| `/ping` | Liveness + ffmpeg check |
| `/restart` | **Owner only** (set `OWNER_ID`) — real process restart via exec |

## Deploy on Botkeep

1. Create a **Python** app/server on Botkeep, connect this GitHub repo
   (branch `arena/ecd5198f-hsubbotkeep`) or upload the ZIP.
2. **Install command** (if the panel asks): `pip install -r requirements.txt`
3. **Startup command:** `python bot.py`
4. Set these **environment variables** on the app (see `.env.example`):
   - `API_ID`, `API_HASH` — from <https://my.telegram.org/apps>
   - `BOT_TOKEN` — from [@BotFather](https://t.me/BotFather)
   - `OWNER_ID` — your Telegram user id (get it from [@userinfobot](https://t.me/userinfobot)); enables `/restart`
   - `BASE_URL` — the **public URL of this app** on Botkeep, no trailing slash
     (e.g. `https://your-app.botkeep...`). Required so preview links open from
     your phone. If it logs `BASE_URL is not set`, links will use localhost.
   - `PORT` — leave default `8080`, unless your Botkeep app shows a specific port.
   - **Alternative:** if the panel env section is confusing, create a `.env` file
     next to `bot.py` (copy `.env.example` → `.env`, fill real values) — the bot
     now loads it as a fallback. Never commit `.env` to GitHub (it's gitignored).
5. Start the app, open your bot, send `/start`, then a video.

### No Docker / ffmpeg

Botkeep's Python runtime has no ffmpeg and no Docker is needed: the bot
resolves an ffmpeg **with libass** in this order — `$FFMPEG_PATH` → system
ffmpeg → the binary bundled inside the `imageio-ffmpeg` pip wheel (this is
the one that normally applies) → `static-ffmpeg` download. Bundled DejaVu
fonts in `fonts/` are passed to libass via `fontsdir`, so subtitles render
even on a bare slim image. Bundled families: Liberation Sans/Serif/Mono (Arial/Times/
Courier look-alikes), Montserrat, Poppins, Roboto, Open Sans, Lato, DejaVu — each with
Bold/Italic. Common proprietary ASS fontnames (Arial, Times New Roman, Calibri, Verdana…)
are mapped to these bundled equivalents instead of a random fallback; any other ASS
font keeps its name and uses the bundled face if present.

## Files

- `bot.py` — Telegram handlers, single-job queue, progress bars, `/restart`
- `media.py` — ffmpeg resolution, probing, auto-quality decisions, ASS style
  patching (font preserved, size/position overridden), burn-in encode
- `webpreview.py` — temporary preview page (aiohttp): real video + range
  streaming, position/size sliders, single-use expiring token
- `store.py` — per-user settings persisted to `data/settings.json`
- `config.py` — env configuration
- `tests/smoke_test.py` — offline end-to-end test of probe/auto/preview/burn

## Limits & tuning (env vars)

| Var | Default | Meaning |
|---|---|---|
| `MAX_INPUT_MB` | `500` | Reject larger videos before downloading |
| `PREVIEW_TIMEOUT_SEC` | `900` | Preview link lifetime |
| `SUB_WAIT_SEC` | `300` | Time allowed to send the subtitle after the video |
| `ENCODE_TIMEOUT_SEC` | `7200` | Hard cap on one encode |
| `FFMPEG_THREADS` | `1` | Keep at 1 on the free plan so the bot stays responsive |

## Local test

```bash
pip install -r requirements.txt
python tests/smoke_test.py   # probe + auto-quality + preview server + real burn, no Telegram needed
```
