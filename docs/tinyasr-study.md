# Studying TinyASR and running it locally

Notes from reading the Hugging Face model card ([TelegramMessenger/TinyASR](https://huggingface.co/TelegramMessenger/TinyASR)) and the upstream repository ([dkaraush/tinyasr](https://github.com/dkaraush/tinyasr)), plus how this demo puts it together on the test machine.

## 1. What TinyASR is

- A lightweight **speech recognition library** (Rust, no external crate dependencies) plus a family of **INT4-quantised models** with float32 checkpoints. Models are **~30–38 MiB each**, cover **75 languages / script variants** across **38 language packs**, and load in roughly **~46 MB of RAM** per model (INT4 weights stay quantised in memory).
- Same core runs on phones, desktops and browsers (WebAssembly). Upstream reports ~39× realtime on a Galaxy Z Fold7, ~155× realtime on an Apple M5 Pro (4 threads) and ~65× in single-threaded WASM.
- Two modes in the native API:
  - **Live session** (`tinyasr_session_*`): streaming with partial results, end-of-turn detection and full-context re-decodes.
  - **Recorded file** (`tinyasr_file_*`, what this demo uses): chunked full-context decoding with a bounded sliding window (~2–3 MiB audio RAM even for hour-long audio), incremental `tinyasr_file_next()` pieces of final words.

### Built-in capabilities (supported output options)

| Capability | How it shows up | Used in this demo |
| --- | --- | --- |
| Punctuation & capitalisation | Included in word text | Yes |
| Word-level timestamps | Each word has `start` / `end` seconds | Yes — clickable words, SRT/VTT/JSON export, karaoke highlight |
| Automatic paragraph / line breaks | Optional **tinypar** model (`tinypar.tpar`, ~700 KB) inserts `"\n"` / `"\n\n"` join tokens | Yes — toggle “Paragraph breaks” in the UI |
| Voice activity detection | Built-in **Silero VAD v5/v6** (`silero_vad.onnx`, ~1.9 MB) | Always active inside the library; also used by tinylid |
| Spoken language identification | **tinylid** (`tinylid.bin`, ~3.9 MB, 78 languages, 4-bit Whisper-tiny encoder + VAD) | Auto-detect language mode, with confidence chips |
| Context biasing | Title / caption / description weighted 2.0 / 1.3 / 1.0, default score 1.5; filters common single-token words using the model’s BPE vocab. Applied only with beam ≥ 2 (it is shallow fusion inside beam search) | Yes — “Context biasing” panel |
| Beam width | Full-context pass beam (default 4, 1 = greedy) | Yes — 1 / 2 / 4 / 6 |
| Multi-language packs | One language per recognition; e.g. hi pack has `hi` (Hinglish-friendly, inline English), `hi-Deva` (pure Devanagari), `mr`, `mr-Deva`, `ur` | Yes — language dropdown lists every installed code |
| Threads / parallel-for | `tinyasr_set_threads` or custom pool | Yes — 4 performance cores on this M2 |

### What TinyASR does **not** do

- **No emotion recognition, sentiment, tone or reaction detection.** The model outputs text and timings only. This demo therefore adds **manual** reaction markers (👍 🔥 ❤️ 😂 🤔 ⭐), free-form tags and notes for organising the library — clearly labelled in the UI as user labels, not model inference.
- No speaker diarization (who spoke when), no translation, no audio event tagging, no confidence per word.
- No built-in link downloader or media converter. YouTube / MP3 / MP4 handling is done around the model with **yt-dlp** + **ffmpeg** in this project.

## 2. Model files relevant to English and Hindi

From `https://huggingface.co/TelegramMessenger/TinyASR/tree/main/models`:

| HF file | Unpacked name | Size (gzip → unpacked) | Languages (codes) |
| --- | --- | --- | --- |
| `en-ru-uk.tzf.gz` | `en-ru-uk.tzf` | 31.9 MiB → 36.5 MiB | `en`, `ru`, `uk` |
| `hi-mr-ur.tzf.gz` | `hi-mr-ur.tzf` | 30.4 MiB → 40.9 MiB | `hi`, `hi-Deva`, `mr`, `mr-Deva`, `ur` |
| `silero_vad.onnx.gz` | `silero_vad.onnx` | 1.85 MiB → 2.1 MiB | VAD |
| `tinypar.tpar.gz` | `tinypar.tpar` | 0.68 MiB → 0.77 MiB | paragraph / line breaks |
| `tinylid.bin.gz` | `tinylid.bin` | 3.7 MiB → 4.1 MiB | spoken language ID (78 languages) |

The library expects **uncompressed** `.tzf`, `.onnx`, `.tpar` and `.bin` files; `scripts/setup.sh` streams each download through `gunzip`.

Benchmarks from the model card (FLEURS / Common Voice 17, WER / CER):

- English: 7.8 / 3.4 (FLEURS), 13.5 / 6.6 (CV17) — in the same range as Apple Speech / MLKit in the card.
- Hindi: 10.4 / 3.9 (FLEURS), 10.8 / 4.1 (CV17) — clearly ahead of MLKit / Apple Speech / Apple Dict in the card.
- Same packs also provide Russian, Ukrainian, Marathi and Urdu (plus `hi-Deva` / `mr-Deva` script variants).

## 3. How the native library is built and called

The upstream Cargo.toml declares `crate-type = ["rlib", "staticlib"]`. For a scripting-friendly binding this project patches it to also build a **`cdylib`** (`libtinyasr.dylib` on macOS, `.so` on Linux):

```bash
git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr.git vendor/tinyasr
git -C vendor/tinyasr sparse-checkout init --cone
git -C vendor/tinyasr sparse-checkout set src include
git -C vendor/tinyasr checkout 39021c5372df3d311c9968583c60331e03ab097b   # pinned in scripts/setup.sh
# Cargo.toml: crate-type = ["rlib", "staticlib", "cdylib"]
cargo build --release --features c-api
```

That produced `vendor/tinyasr/target/release/libtinyasr.dylib` (API version 10) in about 10 seconds on the M2.

C API used (from `include/tinyasr.h` and `include/tinylid.h`):

- `tinyasr_load_file(asr, vad, err, err_len)`, `tinyasr_set_para_file(...)`, `tinyasr_set_threads(m, n)`, `tinyasr_free(m)`
- `tinyasr_file_new(m, lang, beam, err, err_len)`, `tinyasr_file_set_context(f, title, description, caption, score)`, `tinyasr_file_push(f, pcm, n)`, `tinyasr_file_finish(f)`, `tinyasr_file_next(f)` → JSON array of `{text,start,end,join?}`, `tinyasr_file_lang(f)`, `tinyasr_file_free(f)`
- `tinylid_load`, `tinylid_set_vad`, `tinylid_set_threads`, `tinylid_speech`, `tinylid_predict`, `tinylid_detect`

`server/tinyasr_engine.py` binds these with Python’s `ctypes`, calls the file API with 5-second chunks of 16 kHz mono float32 PCM, and drains ready pieces after each push. Returned strings are UTF-8 JSON owned by the object; the binding parses them immediately.

## 4. What we ran on this machine

Test machine: **Apple M2, 8 GB RAM** (4 performance + 4 efficiency cores), macOS (Darwin 25.5), Python 3.14, ffmpeg 9.0.2, Node 26.12 (for yt-dlp’s YouTube JS challenges), Rust 1.101.

Measured with `TINYASR_THREADS=4` (performance cores), beam 4, tinypar on:

| Input | Audio length | Transcribe time | Speed |
| --- | --- | --- | --- |
| English TTS sample (macOS `say`, `web/samples/en-sample.wav`) | 14.1 s | 0.36–0.49 s | 29–40× realtime |
| Hindi TTS sample (`say -v Lekha`, `web/samples/hi-sample.wav`) | 11.2 s | 0.33–0.41 s | 27–34× realtime |
| 45 s two-paragraph English recording | 45.2 s | 0.72 s | 62.6× realtime |
| YouTube “Me at the zoo” (19.1 s, incl. yt-dlp download + ffmpeg) | 19.1 s | 0.35 s ASR (3.35 s total) | 54× realtime ASR |
| 4.5 min repeated English clip (cancel test) | 271 s | runs in a few seconds | — |

Other observations:

- Model load: ~0.18 s per `.tzf` (+ tinypar); tinylid load + VAD ~0.02 s.
- Server process `phys_footprint`: ~77 MB while one model is cached, peak ~189 MB with both English and Hindi packs loaded, tinypar, tinylid, VAD and in-flight audio buffers.
- `tinylid` auto-detect returned `en` at 83–90% for the English clips and `hi` at 93% for the Hindi clip.
- The long 45 s clip came back with a real paragraph break (`\n\n` token at 19.88 s) from tinypar, and word timings were accurate to a few hundredths of a second.
- Disk usage: models ~87 MB on disk, build tree ~59 MB, venv 16 MB.

## 5. Why this architecture

```
Browser UI (vanilla HTML/CSS/JS)
   │  JSON + raw uploads + Range media playback (same origin, 127.0.0.1)
   ▼
server/app.py  (Python stdlib ThreadingHTTPServer, no pip deps)
   ├─ JobManager (single background worker queue, cancellation, progress)
   │    ├─ Upload → media store → ffmpeg → f32le 16 kHz mono stream
   │    ├─ URL → yt-dlp (YouTube / other sites) or direct HTTP fallback → ffmpeg
   │    ├─ Auto language → tinylid (VAD-filtered speech, ≤60 s)
   │    └─ → tinyasr_file_* → words → segments / paragraphs
   ├─ Library (SQLite data/library.db + media in data/media/)
   └─ ctypes → vendor/tinyasr/target/release/libtinyasr.dylib
```

- **Native library, not WASM**: on this Mac the native build uses 4 performance cores and runs ~30–60× realtime. The server is plain Python stdlib, so there are no Python packages to install for the app itself; only `yt-dlp` lives in `.venv`.
- **Why a Python layer at all**: the C API needs JSON parsing, audio conversion, URL downloads, a saved library and a browser UI; Python’s stdlib covers HTTP, SQLite, ctypes and subprocess without extra dependencies.
- **One worker**: sequential jobs keep progress/cancellation simple and keep peak memory predictable. Models are cached per `(pack, paragraph)` key.
- **Media kept for playback**: uploaded files and downloaded media (audio or video) are moved into `data/media/` and served with HTTP Range support, so the transcript player can seek and clicking a word jumps to that timestamp.

## 6. Upstream web demo vs. this demo

The upstream `web/index.html` is a pure-browser WASM demo with live microphone streaming, multiple models and tinylid auto-detect; it needs the WASM builds and decompresses `.gz` models in the browser. This project instead builds on the native library and adds the parts needed for a practical local desk: link ingestion (YouTube / direct MP3 / MP4), ffmpeg extraction, an offline library with search and manual labels, exports (TXT/SRT/VTT/JSON), and a custom UI. Live streaming from the mic is not implemented here — the Record tab captures a clip and runs it through the same file pipeline.
