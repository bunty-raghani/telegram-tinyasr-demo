# TinyASR Studio

A local transcription desk for **English and Hindi** (plus Russian, Ukrainian, Marathi and Urdu from the same model packs), powered by Telegram’s open-source [TinyASR](https://huggingface.co/TelegramMessenger/TinyASR) engine running natively on your Mac.

Upload an audio or video file, paste a **YouTube / MP3 / MP4 link**, or record from your microphone — the demo extracts the audio with ffmpeg, detects the spoken language with tinylid, transcribes with tinyasr, and keeps a searchable offline library with timestamps, exports and your own labels.

![TinyASR Studio result view](docs/screenshot.png)

## What you get

- **Two language packs installed**: `en-ru-uk` (English, Russian, Ukrainian) and `hi-mr-ur` (Hindi, Marathi, Urdu, with `hi` = Hinglish-friendly and `hi-Deva` = pure Devanagari variants).
- **All three input modes**
  - **Upload** — drag & drop or browse audio/video (MP3, WAV, M4A, MP4, MOV, WebM, MKV…), up to 500 MB / 180 minutes.
  - **Paste link** — YouTube links via yt-dlp, direct `.mp3` / `.mp4` URLs (direct HTTP fallback even if yt-dlp can’t handle a site) and other yt-dlp-supported pages.
  - **Record** — capture a clip from the mic in the browser, then transcribe it.
- **TinyASR options exposed in the UI**
  - Language: auto-detect (tinylid) or pick a specific language/variant.
  - Beam width: 1 (greedy, fastest) / 2 / 4 (default) / 6.
  - Paragraph breaks with tinypar (on/off).
  - Context biasing: names/title, caption, description, bias strength (needs beam width 2 or higher — it is applied inside the beam search).
  - Word timestamps, segment timestamps, click-a-word-to-play, karaoke highlight while playing.
  - Auto-save to library on/off.
- **Result & library**
  - Editable title, **Copy text**, export **TXT / SRT / VTT / JSON**.
  - Saved library (`data/library.db` + `data/media/`) with search, language/tag/reaction filters, media playback (audio or video player with Range requests), delete.
  - **Manual labels**: reaction markers (👍 Useful, 🔥 Important, ❤️ Love, 😂 Funny, 🤔 Follow up, ⭐ Revisit), tags and notes.
- **Runs offline after setup**: the browser only talks to `127.0.0.1`. No accounts, no API keys, no telemetry.

> **About “emotions / reactions”:** TinyASR does not detect emotion, tone or sentiment — it outputs text with word timings. The reaction buttons, tags and notes in this demo are **your own manual labels** for organising the library (the UI says so too). No fake AI emotion score is generated.

## Quick start

Requirements: macOS or Linux, Python 3.10+, internet for the one-time setup.

```bash
cd /Users/bunty/Github/bunty-raghani/telegram-tinyasr-demo
./scripts/setup.sh     # one-time: tools check, Rust + tinyasr build, models (~87 MB), yt-dlp venv
./run.sh               # starts http://127.0.0.1:8765 and opens your browser
```

`scripts/setup.sh` is idempotent and skips anything already done. On this machine it has already been run — models, the native library and `.venv` are in place, so `./run.sh` is all you need.

`./run.sh --port 8770 --no-browser` works too. Environment variables: `PORT`, `HOST` (default `127.0.0.1`), `TINYASR_THREADS`, `TINYASR_DATA_DIR`, `TINYASR_MODELS_DIR`, `TINYASR_MAX_UPLOAD_MB`, `TINYASR_MAX_DOWNLOAD_MB`, `TINYASR_MAX_DURATION_MIN`, `TINYASR_ALLOW_LOCAL_URLS=1` (testing only), `TINYASR_LIB`, `YTDLP_BIN`, `FFMPEG_BIN`, `TINYASR_QUIET=1` (no request logs), `TINYASR_LOG_POLLS=1` (also log the UI’s job-status/media polling GETs).

### Try it in 30 seconds

1. `./run.sh` → open <http://127.0.0.1:8765>.
2. In the **Upload file** tab click **English sample** (or **हिंदी sample**) → **Transcribe**.
3. Or switch to **Paste link**, click **YouTube example** (or paste any YouTube / direct MP3 / MP4 URL) → **Transcribe link**.
4. Edit the title, tick a reaction, add tags/notes, **Save changes**, then open **Library** to search and filter.

The two sample clips live in `web/samples/` (16 kHz mono WAV, ~440 KB / 350 KB).

## How it works

```
Browser (vanilla HTML/CSS/JS, web/)
   │  JSON API, raw uploads, Range media playback — all on 127.0.0.1
   ▼
server/app.py — Python stdlib HTTP server (ThreadingHTTPServer, no pip dependencies)
   ├─ jobs.py         single background worker queue, progress, cancel, autosave
   ├─ audio_utils.py  yt-dlp download, direct HTTP fallback, ffmpeg f32le stream, URL safety
   ├─ tinyasr_engine.py  ctypes binding → vendor/tinyasr/target/release/libtinyasr.dylib
   ├─ library.py      SQLite library + media files (Range-capable /api/media/<id>)
   └─ data/           library.db, media/, tmp/   (all gitignored)
```

Job pipeline: **download / upload → probe & store media → ffmpeg 16 kHz mono float32 → tinylid auto-detect (optional) → tinyasr file transcription (beam, tinypar, context) → segments / paragraphs → save to library**.

- **Models are loaded lazily** from `models/` and cached per `(pack, paragraph)` setting. Per-model load time is ~0.18 s; both packs together peak around 190 MB process footprint in our tests.
- **One job at a time**: queued jobs show their queue position, and a running job can be cancelled (download process / ffmpeg / decode loop are torn down, media is cleaned up if unsaved).
- **Secrets/URLs**: only `http(s)` links are fetched; `file://` and private/loopback addresses are rejected by default (set `TINYASR_ALLOW_LOCAL_URLS=1` only for local tests). The server binds `127.0.0.1` by default.

### Measured on this machine (Apple M2, 8 GB RAM, 4 performance cores)

| Workload | Audio | Time | Speed |
| --- | --- | --- | --- |
| English sample (upload, auto-detect) | 14.1 s | 0.36–0.49 s | 29–40× realtime |
| Hindi sample (upload, auto-detect) | 11.2 s | 0.33–0.41 s | 27–34× realtime |
| 45 s two-paragraph English recording | 45.2 s | 0.72 s | 62.6× realtime |
| YouTube link (incl. yt-dlp download + ffmpeg) | 19.1 s | 3.35 s total, 0.35 s ASR | 54× realtime ASR |

More detail about the model, the upstream API and the architecture study is in [`docs/tinyasr-study.md`](docs/tinyasr-study.md).

## Project layout

```
telegram-tinyasr-demo/
├── run.sh                  start the local server (opens the browser)
├── Makefile                setup / run / test / clean-data / clean
├── scripts/setup.sh        reproducible one-time setup
├── server/
│   ├── app.py              HTTP server + JSON API + static files + media Range serving
│   ├── jobs.py             job queue and pipeline (download → ffmpeg → tinylid → tinyasr → library)
│   ├── tinyasr_engine.py   ctypes binding for tinyasr + tinylid, model cache, segment builder
│   ├── audio_utils.py      yt-dlp / direct HTTP / ffmpeg / ffprobe helpers
│   └── library.py          SQLite entries + media store
├── web/
│   ├── index.html          UI markup
│   ├── styles.css          visual system (ink + marigold + paper, Fraunces / Manrope / JetBrains Mono / Noto Sans Devanagari)
│   ├── app.js              front-end logic (vanilla ES module, no build step)
│   ├── fonts/              locally bundled WOFF2 subsets + fonts.css
│   └── samples/            en-sample.wav, hi-sample.wav
├── tests/
│   ├── test_api.py         end-to-end API tests (uploads, Hindi, context, validation, cancel, MP3/MP4 URLs, optional YouTube)
│   ├── test_ytdlp.py       yt-dlp output pump tests with fake binaries (progress, errors, cancellation)
│   └── test_units.py       build_segments unit tests
├── docs/
│   ├── tinyasr-study.md    study of the HF model card + upstream repo + local findings
│   └── screenshot.png      screenshot of the result view
├── models/                 downloaded models          (gitignored; created by setup.sh)
├── vendor/tinyasr/         pinned upstream source + build output (gitignored; created by setup.sh)
├── .venv/                  yt-dlp + certifi            (gitignored; created by setup.sh)
└── data/                   library.db, media/, tmp/    (gitignored; created at runtime)
```

## API cheatsheet

All endpoints are same-origin on `http://127.0.0.1:8765`.

| Method & path | Purpose |
| --- | --- |
| `GET /api/status` | Engine, installed packs/languages, tool availability, limits, library stats |
| `POST /api/jobs` | Create a job: `{source:{type:"url",url}, options}` or `{source:{type:"upload",filename}, options}` → returns `job` (and `upload_url` for uploads) |
| `PUT /api/jobs/<id>/upload` | Raw file bytes (`Content-Length` required) for an upload job |
| `GET /api/jobs/<id>` | Job status/stage/progress/partial transcript/result/entry_id |
| `DELETE /api/jobs/<id>` | Cancel an active/queued job, or forget a finished job (unsaved media is removed) |
| `POST /api/entries` | Save an unsaved finished job: `{job_id, overrides?}` |
| `GET /api/entries?q=&language=&tag=&reaction=&limit=&offset=` | List/search saved transcripts |
| `GET /api/entries/<id>` · `PATCH /api/entries/<id>` · `DELETE /api/entries/<id>` | Read, update `{title,tags,reaction,notes}`, delete (and its media) |
| `GET /api/media/<media_id>` | Stored media with `Range` support (audio/video playback) |

`options`: `language` (`"auto"` or a code like `en`, `hi`, `hi-Deva`, `mr`, `ur`, `ru`, `uk`), `beam` (1–8, default 4), `paragraph` (bool), `autosave` (bool), `title`, `context: {title, caption, description, score}`.

## Tests

```bash
python3 -m unittest discover -s tests -v                     # runs 15 tests (the live YouTube test is skipped by default)
TINYASR_TEST_YOUTUBE=1 python3 -m unittest discover -s tests -v   # 16 tests, including a live YouTube download
```

The API tests start their own server on a free port with a temporary data directory, so they never touch your library. They cover: status, English + Hindi upload/auto-detect, `hi-Deva` variant, unsaved→saved flow, context biasing + greedy beam, validation, cancelling awaiting/running jobs, media Range requests, direct MP3 and MP4 URL jobs, static 404s. `tests/test_ytdlp.py` uses fake yt-dlp scripts to verify progress parsing, real error messages and download cancellation without network, and `tests/test_units.py` covers the segment builder.

## Adding more languages

TinyASR ships 38 language packs (see the [HF models folder](https://huggingface.co/TelegramMessenger/TinyASR/tree/main/models)). To add one, for example Spanish/Italian/Portuguese:

1. Download and decompress it into `models/`:
   ```bash
   curl -fL https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models/en-es-it-pt.tzf.gz | gunzip -c > models/en-es-it-pt.tzf
   ```
2. Add a pack entry to `PACKS` in `server/tinyasr_engine.py` with its id, file, display name and language codes (use the codes from the upstream `web/index.html` model list if unsure).
3. Restart `./run.sh`. The language dropdown, auto-detect candidates and library filters update automatically.

## Security & repository hygiene

- **No secrets or API keys are needed or stored.** `.gitignore` excludes `.env*`, `cookies.txt`, keys, `data/` (library DB, uploaded/downloaded media), `temp/`, `models/`, `vendor/`, `.venv/`, build artifacts and logs. Nothing is pushed by this project automatically.
- Uploaded/downloaded media stays on this Mac under `data/media/`; delete an entry to remove its transcript and media, or `make clean-data` to reset the library.
- If YouTube starts refusing downloads, update yt-dlp: `.venv/bin/yt-dlp -U` or `.venv/bin/python -m pip install -U yt-dlp`, or re-run `./scripts/setup.sh`. The demo passes `SSL_CERT_FILE` (certifi) and uses Node as the JS runtime for YouTube’s challenge scripts.
- `cookies.txt` is ignored by git; if you ever need authenticated YouTube access, point yt-dlp at cookies manually (not included here).

## Licences and attribution

- **tinyasr** library and models: © dkaraush, **GPL-3.0-or-later** — <https://github.com/dkaraush/tinyasr>. Because the app links the GPL library, this project is distributed under **GPL-3.0-or-later** as well (see [`LICENSE`](LICENSE)). If you publish or distribute it, keep the source open and include the licence.
- Models: [TelegramMessenger/TinyASR](https://huggingface.co/TelegramMessenger/TinyASR); trained primarily on YODAS v3 (CC BY 3.0). Voice activity detection: Silero VAD (MIT).
- Fonts bundled locally: Fraunces, Manrope, JetBrains Mono, Noto Sans Devanagari (SIL Open Font License 1.1).
- Tools called at runtime (not vendored): ffmpeg (LGPL/GPL depending on build), yt-dlp (Unlicense), Node (for yt-dlp’s YouTube challenge solving).

See [`THIRD_PARTY.md`](THIRD_PARTY.md) for details.
