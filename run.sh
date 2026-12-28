#!/usr/bin/env bash
# Start TinyASR Studio locally. Usage: ./run.sh [--port 8765] [--host 127.0.0.1] [--no-browser]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if [ ! -f "vendor/tinyasr/target/release/libtinyasr.dylib" ] && [ ! -f "vendor/tinyasr/target/release/libtinyasr.so" ]; then
  echo "tinyasr shared library is missing — run ./scripts/setup.sh first." >&2
  exit 1
fi
if [ ! -f "models/en-ru-uk.tzf" ] || [ ! -f "models/hi-mr-ur.tzf" ]; then
  echo "Model files are missing — run ./scripts/setup.sh first." >&2
  exit 1
fi

exec python3 server/app.py "$@"
