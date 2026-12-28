"""Audio/video ingestion helpers: yt-dlp, direct HTTP, ffmpeg/ffprobe.

Everything here is standard-library Python plus the optional yt-dlp binary
(installed into .venv by scripts/setup.sh).
"""
from __future__ import annotations

import glob
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterator, Optional

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_RATE = 16000
MAX_UPLOAD_MB = int(os.environ.get("TINYASR_MAX_UPLOAD_MB", "500"))
MAX_DOWNLOAD_MB = int(os.environ.get("TINYASR_MAX_DOWNLOAD_MB", "500"))
MAX_DURATION_SEC = float(os.environ.get("TINYASR_MAX_DURATION_MIN", "180")) * 60
ALLOW_LOCAL_URLS = os.environ.get("TINYASR_ALLOW_LOCAL_URLS", "0") == "1"

MEDIA_EXTS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wma", ".aiff", ".aif", ".caf",
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".3gp", ".ts", ".flv",
}


class AudioError(RuntimeError):
    pass


class DownloadCancelled(AudioError):
    pass


def which_tool(name: str) -> Optional[str]:
    env_key = {"yt-dlp": "YTDLP_BIN", "ffmpeg": "FFMPEG_BIN", "ffprobe": "FFPROBE_BIN"}.get(name)
    if env_key and os.environ.get(env_key):
        p = Path(os.environ[env_key]).expanduser()
        if p.exists():
            return str(p)
    candidates = [
        ROOT / ".venv" / "bin" / name,
        ROOT / "bin" / name,
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    found = shutil.which(name)
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        c = Path(d) / name
        if c.exists():
            return str(c)
    return None


def tool_versions() -> dict:
    out = {"ffmpeg": which_tool("ffmpeg"), "ffprobe": which_tool("ffprobe"), "yt_dlp": which_tool("yt-dlp"), "yt_dlp_version": None}
    ytdlp = out["yt_dlp"]
    if ytdlp:
        try:
            r = subprocess.run([ytdlp, "--version"], capture_output=True, text=True, timeout=10)
            out["yt_dlp_version"] = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
        except Exception:
            pass
    return out


def _cert_env(base: Optional[dict] = None) -> dict:
    env = dict(os.environ if base is None else base)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if not env.get("SSL_CERT_FILE"):
        certs = glob.glob(str(ROOT / ".venv" / "lib" / "python*" / "site-packages" / "certifi" / "cacert.pem"))
        if certs:
            env["SSL_CERT_FILE"] = certs[0]
    # make sure node (used by yt-dlp for YouTube JS challenges) is discoverable
    path = env.get("PATH", "")
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        if d not in path.split(":"):
            path = path + ":" + d
    env["PATH"] = path
    return env


def probe_duration(path: str | Path) -> Optional[float]:
    ffprobe = which_tool("ffprobe")
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        v = float(r.stdout.strip())
        return v if v > 0 else None
    except Exception:
        return None


def probe_info(path: str | Path) -> dict:
    ffprobe = which_tool("ffprobe")
    if not ffprobe:
        return {}
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return json.loads(r.stdout or "{}")
    except Exception:
        return {}


def _check_url_safety(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise AudioError("Only http:// and https:// links are supported")
    host = parsed.hostname
    if not host:
        raise AudioError("That link has no host name")
    if ALLOW_LOCAL_URLS:
        return
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise AudioError(f"Could not resolve host: {host}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified or ip.is_multicast:
            raise AudioError("Links to private or local network addresses are not allowed")


def _extension_for(url: str, content_type: str = "") -> str:
    path = urllib.parse.urlparse(url).path
    ext = Path(path).suffix.lower()
    if ext in MEDIA_EXTS:
        return ext
    ctype = (content_type or "").split(";")[0].strip().lower()
    mapping = {
        "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
        "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac", "audio/flac": ".flac",
        "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/webm": ".webm",
        "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "video/x-matroska": ".mkv",
    }
    return mapping.get(ctype, ".bin")


def _clean_title(s: str) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:180]


def _direct_download(url: str, out_dir: Path, max_mb: int = MAX_DOWNLOAD_MB,
                     on_progress: Optional[Callable[[float], None]] = None,
                     cancel_event: Optional[threading.Event] = None) -> dict:
    """Download a direct http(s) media URL with urllib, streaming to disk."""
    _check_url_safety(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
        "Accept": "*/*",
    }
    req = urllib.request.Request(url, headers=headers)
    started = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        raise AudioError(f"Download failed: HTTP {e.code} {e.reason}")
    except Exception as e:
        raise AudioError(f"Download failed: {e}")
    with resp:
        ctype = resp.headers.get("Content-Type", "")
        if "text/html" in ctype.lower() or "application/xhtml" in ctype.lower():
            raise AudioError("That link returned a web page, not an audio or video file")
        total = int(resp.headers.get("Content-Length") or 0)
        if total and total > max_mb * 1024 * 1024:
            raise AudioError(f"File is larger than the {max_mb} MB limit")
        cd = resp.headers.get("Content-Disposition", "")
        name = None
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
        if m:
            name = urllib.parse.unquote(m.group(1))
        if not name:
            name = Path(urllib.parse.urlparse(resp.geturl()).path).name or "download"
        ext = _extension_for(url, ctype)
        if not Path(name).suffix:
            name += ext
        dest = out_dir / ("direct" + (Path(name).suffix.lower() if Path(name).suffix.lower() in MEDIA_EXTS else ext))
        got = 0
        last = 0.0
        with open(dest, "wb") as fh:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelled("Download cancelled")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > max_mb * 1024 * 1024:
                    raise AudioError(f"File is larger than the {max_mb} MB limit")
                fh.write(chunk)
                if on_progress and total:
                    now = time.time()
                    if now - last > 0.25:
                        last = now
                        on_progress(min(0.99, got / total))
        if got < 1024:
            raise AudioError("Downloaded file is empty")
        if on_progress:
            on_progress(1.0)
    title = _clean_title(Path(name).stem.replace("_", " ").replace("-", " "))
    return {
        "path": str(dest), "title": title or "Downloaded media", "duration": probe_duration(dest),
        "uploader": None, "thumbnail": None, "extractor": "direct", "original_url": url,
        "filename": name, "elapsed": round(time.time() - started, 2),
    }


def _ytdlp_download(url: str, out_dir: Path, max_mb: int = MAX_DOWNLOAD_MB,
                    on_progress: Optional[Callable[[float], None]] = None,
                    cancel_event: Optional[threading.Event] = None) -> dict:
    ytdlp = which_tool("yt-dlp")
    if not ytdlp:
        raise AudioError("yt-dlp is not installed")
    out_tmpl = str(out_dir / "source.%(ext)s")
    cmd = [ytdlp, "--no-playlist", "--newline", "--progress", "--no-warnings", "--restrict-filenames",
           "--no-mtime", "--write-info-json", "-f", "bestaudio[ext=m4a]/bestaudio/best",
           "-o", out_tmpl, "--print", "after_move:filepath"]
    node = shutil.which("node") or ("/opt/homebrew/bin/node" if Path("/opt/homebrew/bin/node").exists() else None)
    if node:
        cmd += ["--js-runtimes", f"node:{node}"]
    # be polite about very long videos before downloading
    cmd += ["--match-filters", f"duration < {int(MAX_DURATION_SEC)}"]
    cmd.append(url)
    started = time.time()
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, bufsize=1, env=_cert_env(), start_new_session=True,
    )
    lines: list[str] = []
    filepath = None
    last_pct = 0.0

    def pump() -> None:
        nonlocal filepath, last_pct, lines
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            lines.append(line)
            if len(lines) > 400:
                del lines[:-400]
            m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
            if m:
                pct = float(m.group(1)) / 100.0
                if pct >= last_pct:
                    last_pct = pct
                    if on_progress:
                        on_progress(min(0.99, pct))
                continue
            if line.startswith("[download] Destination:"):
                continue
            cand = line.strip()
            if cand and not cand.startswith("[") and not cand.startswith("ERROR") and Path(cand).exists():
                filepath = cand

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Download cancelled")
            time.sleep(0.15)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        reader.join(timeout=3)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
    if proc.returncode != 0 and not filepath:
        errs = [l for l in lines if l.startswith("ERROR:")] or lines[-4:]
        msg = "\n".join(errs[-6:]) or f"yt-dlp exited with status {proc.returncode}"
        msg = msg.replace("ERROR: ", "")
        raise AudioError(msg[:600])
    # locate info json + media file (prefer printed path)
    info = {}
    info_files = sorted(out_dir.glob("source.info.json"))
    if info_files:
        try:
            info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
        except Exception:
            info = {}
    if not filepath or not Path(filepath).exists():
        cands = [p for p in out_dir.glob("source.*") if p.suffix != ".json" and p.is_file() and p.stat().st_size > 1024]
        if not cands:
            raise AudioError("yt-dlp did not produce a media file")
        filepath = str(max(cands, key=lambda p: p.stat().st_mtime))
    size_mb = Path(filepath).stat().st_size / (1024 * 1024)
    if size_mb > max_mb:
        try:
            os.remove(filepath)
        except OSError:
            pass
        raise AudioError(f"Downloaded file is larger than the {max_mb} MB limit")
    if on_progress:
        on_progress(1.0)
    duration = info.get("duration") or probe_duration(filepath)
    title = _clean_title(info.get("title") or Path(filepath).stem)
    return {
        "path": str(Path(filepath)),
        "title": title or "Downloaded media",
        "duration": float(duration) if duration else None,
        "uploader": info.get("uploader") or info.get("channel"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key") or info.get("extractor") or "yt-dlp",
        "original_url": url,
        "webpage_url": info.get("webpage_url") or url,
        "filename": info.get("filename") or Path(filepath).name,
        "elapsed": round(time.time() - started, 2),
    }


def download_media(url: str, out_dir: Path, on_progress: Optional[Callable[[float], None]] = None,
                   cancel_event: Optional[threading.Event] = None,
                   on_tool: Optional[Callable[[str], None]] = None) -> dict:
    """Download a YouTube / direct media link into out_dir. Tries yt-dlp then direct HTTP."""
    url = (url or "").strip()
    _check_url_safety(url)
    out_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    if which_tool("yt-dlp"):
        if on_tool:
            on_tool("yt-dlp")
        try:
            res = _ytdlp_download(url, out_dir, on_progress=on_progress, cancel_event=cancel_event)
            # duration guard for metadata without filter (e.g. info only)
            if res.get("duration") and res["duration"] > MAX_DURATION_SEC:
                raise AudioError(f"Video is longer than the {int(MAX_DURATION_SEC/60)} minute limit")
            return res
        except DownloadCancelled:
            raise
        except AudioError as e:
            errors.append(f"yt-dlp: {e}")
    # Fallback: direct HTTP(S) download (works for plain .mp3/.mp4 links even without yt-dlp)
    if on_tool:
        on_tool("http")
    try:
        res = _direct_download(url, out_dir, on_progress=on_progress, cancel_event=cancel_event)
        if res.get("duration") and res["duration"] > MAX_DURATION_SEC:
            raise AudioError(f"Media is longer than the {int(MAX_DURATION_SEC/60)} minute limit")
        return res
    except DownloadCancelled:
        raise
    except AudioError as e:
        errors.append(f"direct: {e}")
    raise AudioError("Could not download that link. " + " | ".join(errors))


def pcm_stream(path: str | Path, cancel_event: Optional[threading.Event] = None,
               chunk_seconds: float = 5.0) -> Iterator[bytes]:
    """Yield raw little-endian float32 mono 16 kHz PCM chunks from any media file via ffmpeg."""
    ffmpeg = which_tool("ffmpeg")
    if not ffmpeg:
        raise AudioError("ffmpeg is not installed (brew install ffmpeg)")
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
           "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0)
    chunk_bytes = int(SAMPLE_RATE * 4 * chunk_seconds)
    assert proc.stdout is not None
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled("Transcription cancelled")
            buf = proc.stdout.read(chunk_bytes)
            if not buf:
                break
            yield buf
        rc = proc.wait(timeout=30)
        err = b""
        if proc.stderr is not None:
            try:
                err = proc.stderr.read() or b""
            except Exception:
                pass
        if rc != 0 and err:
            msg = err.decode("utf-8", "replace").strip().splitlines()[-1] if err else ""
            raise AudioError(f"ffmpeg could not decode audio: {msg[:300]}")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def media_mime_for(path: str | Path) -> str:
    import mimetypes
    ext = Path(path).suffix.lower()
    known = {
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
        ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
        ".webm": "audio/webm", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
        ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".3gp": "video/3gpp",
    }
    if ext in known:
        return known[ext]
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def is_video_path(path: str | Path) -> bool:
    return media_mime_for(path).startswith("video/")
