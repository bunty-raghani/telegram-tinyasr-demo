#!/usr/bin/env python3
"""TinyASR Studio local server: static UI + JSON API (stdlib only).

Run:  python3 server/app.py [--port 8765] [--host 127.0.0.1] [--no-browser]
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import audio_utils  # noqa: E402
from server.jobs import JobManager, JobValidationError  # noqa: E402
from server.library import Library  # noqa: E402
from server.tinyasr_engine import (  # noqa: E402
    EngineError, EngineUnavailable, PACKS, get_engine, performance_cores,
)

WEB_DIR = ROOT / "web"
DATA_DIR = Path(os.environ.get("TINYASR_DATA_DIR") or (ROOT / "data"))
MODELS_DIR = Path(os.environ.get("TINYASR_MODELS_DIR") or (ROOT / "models"))
MAX_JSON_BYTES = 1024 * 1024

STATE: dict = {}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}


def _engine_status() -> dict:
    engine = STATE["engine"]
    eng = {
        "available": bool(engine.available()),
        "version": engine.version,
        "threads": engine.threads,
        "lib": str(engine.lib_path) if engine.lib_path else None,
        "load_error": engine.load_error,
        "loaded_models": engine.loaded_models(),
        "models_dir": str(engine.models_dir),
    }
    packs = []
    for p in engine.packs():
        packs.append({
            "id": p.id, "file": p.file, "name": p.name, "short": p.short,
            "download_mb": p.download_mb, "installed": p.installed, "size_bytes": p.size_bytes,
            "languages": p.languages,
        })
    extras = {name: (engine.models_dir / f).exists() for name, f in (
        ("vad", "silero_vad.onnx"), ("paragraphs", "tinypar.tpar"), ("lid", "tinylid.bin"),
    )}
    tools = audio_utils.tool_versions()
    library = STATE["library"]
    return {
        "ok": True,
        "engine": eng,
        "packs": packs,
        "languages": engine.installed_languages(),
        "auto_candidates": engine.auto_candidates() if engine.available() else "",
        "assets": extras,
        "tools": {
            "ffmpeg": bool(tools["ffmpeg"]), "ffprobe": bool(tools["ffprobe"]),
            "yt_dlp": bool(tools["yt_dlp"]), "yt_dlp_version": tools["yt_dlp_version"],
        },
        "limits": {
            "max_upload_mb": audio_utils.MAX_UPLOAD_MB,
            "max_download_mb": audio_utils.MAX_DOWNLOAD_MB,
            "max_duration_min": int(audio_utils.MAX_DURATION_SEC / 60),
        },
        "library": library.stats(),
        "features": {
            "languages": ["en", "hi", "hi-Deva", "ru", "uk", "mr", "ur"],
            "word_timestamps": True,
            "paragraphs": bool(extras["paragraphs"]),
            "vad": bool(extras["vad"]),
            "language_id": bool(extras["lid"]),
            "context_biasing": True,
            "streaming_live": False,
            "emotion_detection": False,
        },
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TinyASR-Studio/1.0"
    sys_version = ""

    # ------------------------------------------------------------- helpers
    def log_message(self, fmt, *args):  # noqa: A003
        if os.environ.get("TINYASR_QUIET", "0") == "1":
            return
        msg = fmt % args
        # The UI polls job state several times a second and the browser fetches media in
        # Range chunks; keep those successful GETs out of the terminal unless asked for.
        if os.environ.get("TINYASR_LOG_POLLS", "0") != "1":
            if re.match(r'^"GET /api/jobs/[a-f0-9]+ HTTP/1\.[01]" 200 ', msg):
                return
            if re.match(r'^"GET /api/media/[a-f0-9]+ HTTP/1\.[01]" 20[06] ', msg):
                return
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
        sys.stderr.flush()

    def handle_one_request(self):
        # Browsers routinely reset idle keep-alive connections and abort media Range
        # requests while seeking. Those are normal disconnects, not server errors, so
        # close quietly instead of letting socketserver print a traceback.
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, data, extra_headers: Optional[dict] = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_JSON_BYTES:
            raise ApiError(413, "Request body is too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "Invalid JSON body")
        if not isinstance(data, dict):
            raise ApiError(400, "JSON body must be an object")
        return data

    def _query(self) -> dict:
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        return {k: v[-1] for k, v in q.items()}

    # -------------------------------------------------------------- routes
    def do_GET(self):  # noqa: N802
        try:
            self._route_get()
        except ApiError as e:
            self._send_json(e.status, {"ok": False, "error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._send_json(500, {"ok": False, "error": f"Server error: {e}"})
            except Exception:
                pass

    def do_POST(self):  # noqa: N802
        try:
            self._route_post()
        except ApiError as e:
            self._send_json(e.status, {"ok": False, "error": e.message})
        except JobValidationError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._send_json(500, {"ok": False, "error": f"Server error: {e}"})
            except Exception:
                pass

    def do_PUT(self):  # noqa: N802
        self.do_POST()

    def do_PATCH(self):  # noqa: N802
        try:
            path = urllib.parse.urlparse(self.path).path
            m = re.fullmatch(r"/api/entries/([a-zA-Z0-9_-]+)", path)
            if not m:
                raise ApiError(404, "Not found")
            self._handle_patch_entry(m.group(1))
        except ApiError as e:
            self._send_json(e.status, {"ok": False, "error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._send_json(500, {"ok": False, "error": f"Server error: {e}"})
            except Exception:
                pass

    def do_DELETE(self):  # noqa: N802
        try:
            self._route_delete()
        except ApiError as e:
            self._send_json(e.status, {"ok": False, "error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._send_json(500, {"ok": False, "error": f"Server error: {e}"})
            except Exception:
                pass

    def _route_get(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/status":
            self._send_json(200, _engine_status())
            return
        if path == "/api/jobs":
            self._send_json(200, {"ok": True, "jobs": STATE["jobs"].list_jobs()})
            return
        m = re.fullmatch(r"/api/jobs/([a-f0-9]+)", path)
        if m:
            job = STATE["jobs"].get_job(m.group(1))
            if not job:
                raise ApiError(404, "Job not found")
            self._send_json(200, {"ok": True, "job": job})
            return
        if path == "/api/entries":
            q = self._query()
            try:
                limit = max(1, min(200, int(q.get("limit") or 100)))
                offset = max(0, int(q.get("offset") or 0))
            except ValueError:
                limit, offset = 100, 0
            res = STATE["library"].list_entries(
                q=q.get("q", ""), language=q.get("language", ""), tag=q.get("tag", ""),
                reaction=q.get("reaction", ""), limit=limit, offset=offset,
            )
            res["stats"] = STATE["library"].stats()
            self._send_json(200, {"ok": True, **res})
            return
        m = re.fullmatch(r"/api/entries/([a-zA-Z0-9_-]+)", path)
        if m:
            entry = STATE["library"].get_entry(m.group(1))
            if not entry:
                raise ApiError(404, "Entry not found")
            self._send_json(200, {"ok": True, "entry": entry})
            return
        m = re.fullmatch(r"/api/media/([a-f0-9]+)", path)
        if m:
            self._serve_media(m.group(1))
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True})
            return
        self._serve_static(path)

    def _route_post(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        jobs: JobManager = STATE["jobs"]
        if path == "/api/jobs":
            body = self._read_json_body()
            source = body.get("source") if isinstance(body.get("source"), dict) else {}
            stype = source.get("type") or ("upload" if source.get("filename") else "url")
            try:
                if stype == "upload":
                    job, _up = jobs.create_upload_job(body, source.get("filename") or "upload")
                    self._send_json(200, {"ok": True, "job": job, "upload_url": f"/api/jobs/{job['id']}/upload"})
                else:
                    job = jobs.create_url_job(body)
                    self._send_json(200, {"ok": True, "job": job})
            except JobValidationError as e:
                raise ApiError(400, str(e))
            except EngineError as e:
                raise ApiError(400, str(e))
            return
        m = re.fullmatch(r"/api/jobs/([a-f0-9]+)/upload", path)
        if m:
            job_id = m.group(1)
            length_header = self.headers.get("Content-Length")
            if length_header is None:
                raise ApiError(411, "Content-Length is required for uploads")
            try:
                length = int(length_header)
            except ValueError:
                raise ApiError(400, "Invalid Content-Length")
            try:
                job = jobs.finish_upload(job_id, self.rfile, length)
            except KeyError:
                raise ApiError(404, "Job not found")
            except JobValidationError as e:
                raise ApiError(400, str(e))
            self._send_json(200, {"ok": True, "job": job})
            return
        if path == "/api/entries":
            body = self._read_json_body()
            job_id = body.get("job_id")
            if not job_id:
                raise ApiError(400, "job_id is required")
            try:
                entry = jobs.save_job_to_library(job_id, body.get("overrides") if isinstance(body.get("overrides"), dict) else {})
            except KeyError:
                raise ApiError(404, "Job not found")
            except JobValidationError as e:
                raise ApiError(400, str(e))
            self._send_json(200, {"ok": True, "entry": entry})
            return
        m = re.fullmatch(r"/api/entries/([a-zA-Z0-9_-]+)", path)
        if m:
            self._handle_patch_entry(m.group(1))
            return
        raise ApiError(404, "Not found")

    def _handle_patch_entry(self, entry_id: str) -> None:
        body = self._read_json_body()
        allowed = {k: v for k, v in body.items() if k in ("title", "tags", "reaction", "notes", "transcript")}
        if not allowed:
            raise ApiError(400, "Nothing to update (allowed: title, tags, reaction, notes)")
        entry = STATE["library"].update_entry(entry_id, allowed)
        if not entry:
            raise ApiError(404, "Entry not found")
        self._send_json(200, {"ok": True, "entry": entry})

    def _route_delete(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/jobs/([a-f0-9]+)", path)
        if m:
            jobs: JobManager = STATE["jobs"]
            job = jobs.get_job(m.group(1))
            if not job:
                raise ApiError(404, "Job not found")
            if job["status"] in ("awaiting_upload", "queued", "processing"):
                job = jobs.cancel_job(m.group(1))
                self._send_json(200, {"ok": True, "job": job, "cancelled": True})
            else:
                jobs.delete_job(m.group(1))
                self._send_json(200, {"ok": True, "deleted": True})
            return
        m = re.fullmatch(r"/api/entries/([a-zA-Z0-9_-]+)", path)
        if m:
            ok = STATE["library"].delete_entry(m.group(1))
            if not ok:
                raise ApiError(404, "Entry not found")
            self._send_json(200, {"ok": True, "deleted": True})
            return
        raise ApiError(404, "Not found")

    # -------------------------------------------------------------- static
    def _serve_static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            rel = "index.html"
        elif path.startswith("/static/"):
            rel = path[len("/static/"):]
        else:
            rel = path.lstrip("/")
        # prevent traversal
        candidate = (WEB_DIR / rel).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
        except ValueError:
            raise ApiError(404, "Not found")
        if not candidate.is_file():
            # Only navigational routes (no file extension, e.g. /library) fall back to the
            # app shell. A missing asset such as /foo.js must be a real 404, not index.html.
            if not path.startswith("/api/") and "." not in Path(path).name:
                candidate = WEB_DIR / "index.html"
            else:
                raise ApiError(404, "Not found")
        ctype = CONTENT_TYPES.get(candidate.suffix.lower()) or mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        data = candidate.read_bytes()
        self._send_bytes(200, data, ctype, {"Cache-Control": "no-cache"})

    # --------------------------------------------------------------- media
    def _serve_media(self, media_id: str) -> None:
        library: Library = STATE["library"]
        p = library.media_path(media_id)
        if not p or not p.is_file():
            raise ApiError(404, "Media not found")
        rec = library.get_media_record(media_id)
        ctype = (rec or {}).get("media_mime") or audio_utils.media_mime_for(p)
        size = p.stat().st_size
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if range_header:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                suffix = int(m.group(2))
                start = max(0, size - suffix)
                end = size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "private, max-age=3600")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(p, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def build_server(host: str, port: int):
    engine = get_engine()
    library = Library(DATA_DIR / "library.db", DATA_DIR / "media")
    jobs = JobManager(engine, library, DATA_DIR / "tmp", DATA_DIR)
    STATE["engine"] = engine
    STATE["library"] = library
    STATE["jobs"] = jobs

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            # Disconnects during response writes are expected (seek/close in the browser).
            exc = sys.exc_info()[1]
            if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
                return
            super().handle_error(request, client_address)

    httpd = Server((host, port), Handler)
    return httpd


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="TinyASR Studio local demo server")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    httpd = build_server(args.host, args.port)
    status = _engine_status()
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}/"
    print("\n  TinyASR Studio")
    print("  " + "-" * 48)
    eng = status["engine"]
    if eng["available"]:
        print(f"  Engine     : tinyasr v{eng['version']} ({eng['threads']} threads)")
    else:
        print(f"  Engine     : NOT AVAILABLE - {eng['load_error']}")
    installed = [p["short"] for p in status["packs"] if p["installed"]]
    print(f"  Models     : {', '.join(installed) if installed else 'none installed (run scripts/setup.sh)'}")
    tools = status["tools"]
    print(f"  Media tools: ffmpeg {'ok' if tools['ffmpeg'] else 'MISSING'}, yt-dlp {'ok (' + (tools['yt_dlp_version'] or '') + ')' if tools['yt_dlp'] else 'MISSING'}")
    print(f"  Open       : {url}")
    print("  Press Ctrl+C to stop\n", flush=True)
    if not args.no_browser and os.environ.get("TINYASR_NO_BROWSER", "0") != "1":
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping…")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
