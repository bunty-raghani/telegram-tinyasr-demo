#!/usr/bin/env bash
# TinyASR Studio — one-time local setup.
#   ./scripts/setup.sh [--skip-build] [--skip-models] [--skip-tools]
#
# What it does:
#   1. checks python3, ffmpeg/ffprobe (installs via Homebrew if missing on macOS)
#   2. installs a minimal Rust toolchain with rustup if cargo is missing
#   3. fetches the pinned tinyasr source (sparse checkout: src + include), builds
#      vendor/tinyasr/target/release/libtinyasr.{dylib,so} (GPL-3.0-or-later)
#   4. downloads the English (en-ru-uk), Hindi (hi-mr-ur), Silero VAD, tinypar and
#      tinylid model files from huggingface.co/TelegramMessenger/TinyASR into models/
#   5. creates .venv with yt-dlp + certifi for YouTube / link downloads
#
# Models (~80 MB) and build output are ignored by git; nothing here needs an API key.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

TINYASR_COMMIT="39021c5372df3d311c9968583c60331e03ab097b"
TINYASR_REPO="https://github.com/dkaraush/tinyasr.git"
HF_MODELS_BASE="https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models"
TS_DIR="$ROOT/vendor/tinyasr"

SKIP_BUILD=0
SKIP_MODELS=0
SKIP_TOOLS=0
for arg in "$@"; do
  case "$arg" in
    --skip-build) SKIP_BUILD=1 ;;
    --skip-models) SKIP_MODELS=1 ;;
    --skip-tools) SKIP_TOOLS=1 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\n\033[1;33m==>\033[0m \033[1m%s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    \033[0;31m%s\033[0m\n' "$*" >&2; }
die()  { warn "$*"; exit 1; }

# Put rustup's cargo on PATH for this script even if the shell has not sourced it yet.
if [ -f "$HOME/.cargo/env" ]; then
  # shellcheck disable=SC1090
  . "$HOME/.cargo/env"
fi
export PATH="$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

say "TinyASR Studio setup · $ROOT"

# ----------------------------------------------------------------------------- python
command -v python3 >/dev/null 2>&1 || die "python3 is required (3.10 or newer)."
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  die "python3 >= 3.10 is required (found $(python3 --version 2>&1))."
fi
info "python3: $(python3 --version 2>&1)"

# ----------------------------------------------------------------------------- tools
if [ "$SKIP_TOOLS" -eq 0 ]; then
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    if command -v brew >/dev/null 2>&1; then
      info "ffmpeg not found — installing with Homebrew (this can take a few minutes)…"
      brew install ffmpeg
    else
      die "ffmpeg/ffprobe not found. Install ffmpeg (e.g. 'brew install ffmpeg' or 'sudo apt install ffmpeg') and re-run."
    fi
  fi
fi
if command -v ffmpeg >/dev/null 2>&1; then info "ffmpeg: $(ffmpeg -version | head -1 | cut -d' ' -f1-3)"; fi

# ----------------------------------------------------------------------------- rust + tinyasr
if [ "$SKIP_BUILD" -eq 0 ]; then
  if ! command -v cargo >/dev/null 2>&1; then
    info "cargo not found — installing Rust (minimal profile) via rustup…"
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable >/dev/null
    # shellcheck disable=SC1090
  fi
  [ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"
  export PATH="$HOME/.cargo/bin:$PATH"
  command -v cargo >/dev/null 2>&1 || die "Rust installation failed (cargo still not on PATH)."
  info "rustc: $(rustc --version)"

  if [ ! -d "$TS_DIR/.git" ]; then
    say "Fetching tinyasr source (pinned $TINYASR_COMMIT)"
    rm -rf "$TS_DIR"
    mkdir -p "$(dirname "$TS_DIR")"
    git clone --filter=blob:none --no-checkout "$TINYASR_REPO" "$TS_DIR"
    git -C "$TS_DIR" sparse-checkout init --cone
    git -C "$TS_DIR" sparse-checkout set src include
    if ! git -C "$TS_DIR" checkout --quiet "$TINYASR_COMMIT" 2>/dev/null; then
      warn "Pinned commit not found upstream; using the latest main branch instead."
      git -C "$TS_DIR" checkout --quiet main || git -C "$TS_DIR" checkout --quiet master
    fi
  else
    info "tinyasr source already present at $TS_DIR"
  fi

  # Build a shared library too (the upstream Cargo.toml only declares rlib + staticlib).
  python3 - "$TS_DIR/Cargo.toml" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
s = p.read_text()
old = 'crate-type = ["rlib", "staticlib"]'
new = 'crate-type = ["rlib", "staticlib", "cdylib"]'
if old in s:
    p.write_text(s.replace(old, new))
PY

  say "Building tinyasr (release, C API) — takes about 10–60 s"
  (cd "$TS_DIR" && cargo build --release --features c-api 2>&1 | tail -4)
  if [ -f "$TS_DIR/target/release/libtinyasr.dylib" ] || [ -f "$TS_DIR/target/release/libtinyasr.so" ]; then
    info "built: $(ls "$TS_DIR"/target/release/libtinyasr.* | tr '\n' ' ')"
    cp -f "$TS_DIR/LICENSE" "$ROOT/LICENSE" 2>/dev/null || true
  else
    die "tinyasr build did not produce libtinyasr.dylib / libtinyasr.so"
  fi
fi

# ----------------------------------------------------------------------------- models
if [ "$SKIP_MODELS" -eq 0 ]; then
  say "Downloading models from huggingface.co/TelegramMessenger/TinyASR"
  mkdir -p "$ROOT/models"
  fetch_model() {
    local remote="$1" local_name="$2"
    local dest="$ROOT/models/$local_name"
    if [ -s "$dest" ]; then
      info "have    $local_name ($(du -h "$dest" | cut -f1))"
      return 0
    fi
    info "fetching $remote …"
    local tmp="$dest.part"
    if curl -fL --retry 3 --retry-delay 2 --connect-timeout 20 -sS "$HF_MODELS_BASE/$remote" | gunzip -c > "$tmp" && [ -s "$tmp" ]; then
      mv "$tmp" "$dest"
      info "saved   $local_name ($(du -h "$dest" | cut -f1))"
    else
      rm -f "$tmp"
      die "Could not download $remote. Check your connection and re-run scripts/setup.sh."
    fi
  }
  fetch_model "en-ru-uk.tzf.gz"  "en-ru-uk.tzf"
  fetch_model "hi-mr-ur.tzf.gz"  "hi-mr-ur.tzf"
  fetch_model "silero_vad.onnx.gz" "silero_vad.onnx"
  fetch_model "tinypar.tpar.gz"  "tinypar.tpar"
  fetch_model "tinylid.bin.gz"   "tinylid.bin"
fi

# ----------------------------------------------------------------------------- yt-dlp
if [ "$SKIP_TOOLS" -eq 0 ]; then
  if [ ! -x "$ROOT/.venv/bin/yt-dlp" ] || ! "$ROOT/.venv/bin/yt-dlp" --version >/dev/null 2>&1; then
    say "Setting up yt-dlp in .venv (for YouTube and other links)"
    if command -v uv >/dev/null 2>&1; then
      uv venv "$ROOT/.venv" >/dev/null
      uv pip install --python "$ROOT/.venv/bin/python" -q -U yt-dlp certifi
    else
      python3 -m venv "$ROOT/.venv"
      "$ROOT/.venv/bin/python" -m pip install -q -U pip yt-dlp certifi
    fi
  fi
  if [ -x "$ROOT/.venv/bin/yt-dlp" ]; then
    info "yt-dlp: $("$ROOT/.venv/bin/yt-dlp" --version)"
  else
    warn "yt-dlp installation failed — YouTube links will not work (direct MP3/MP4 links still do)."
  fi
fi

# ----------------------------------------------------------------------------- summary
say "Done"
info "Models directory : $ROOT/models"
info "Shared library   : $(ls "$ROOT"/vendor/tinyasr/target/release/libtinyasr.* 2>/dev/null | tr '\n' ' ')"
info "Start the demo   : ./run.sh        (then open http://127.0.0.1:8765)"
info "Run tests        : python3 -m unittest discover -s tests -v"
