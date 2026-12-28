# Third-party components and licences

TinyASR Studio itself is licensed under **GPL-3.0-or-later** (see `LICENSE`) because it links against the tinyasr library.

| Component | Where it comes from | Licence | How this project uses it |
| --- | --- | --- | --- |
| **tinyasr** (library, C API, tinylid, tinypar, Silero integration) | <https://github.com/dkaraush/tinyasr> (pinned commit `39021c5372df3d311c9968583c60331e03ab097b`) | GPL-3.0-or-later | Built as a shared library in `vendor/tinyasr` and loaded with `ctypes` |
| **TinyASR models** (`en-ru-uk.tzf`, `hi-mr-ur.tzf`, `tinylid.bin`, `tinypar.tpar`) | <https://huggingface.co/TelegramMessenger/TinyASR> | GPL-3.0-or-later | Downloaded to `models/` by `scripts/setup.sh` (not committed) |
| **Silero VAD** (`silero_vad.onnx`) | <https://github.com/snakers4/silero-vad> | MIT | Downloaded to `models/` by `scripts/setup.sh` (not committed) |
| **Fraunces**, **Manrope**, **JetBrains Mono**, **Noto Sans Devanagari** | Google Fonts | SIL Open Font License 1.1 | WOFF2 subsets bundled in `web/fonts/` |
| **yt-dlp** | <https://github.com/yt-dlp/yt-dlp> | Unlicense | Installed into `.venv` by `scripts/setup.sh`; invoked as a subprocess |
| **ffmpeg / ffprobe** | <https://ffmpeg.org> | LGPL-2.1+ / GPL-2.0+ depending on build | System tool invoked as a subprocess to decode media to 16 kHz mono float32 |
| **Node.js** (optional) | <https://nodejs.org> | MIT | Used by yt-dlp for YouTube JavaScript challenges if present |

Training data note from the upstream model card: the models were trained primarily on YODAS v3 (ESPnet, CC BY 3.0), a corpus of Creative Commons-licensed YouTube audio.
