"""Background transcription jobs: URL download -> media store -> language ID -> tinyasr -> library."""
from __future__ import annotations

import itertools
import json
import os
import queue
import shutil
import sys
import threading
import time
import uuid
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import audio_utils
from .audio_utils import AudioError, DownloadCancelled, MAX_DURATION_SEC, MAX_UPLOAD_MB
from .library import Library, now_iso
from .tinyasr_engine import (
    EngineError, PACKS, SAMPLE_RATE, TinyASREngine, build_segments,
)

ROOT = Path(__file__).resolve().parent.parent
STAGE_LABELS = {
    "awaiting_upload": "Waiting for upload",
    "queued": "Queued",
    "downloading": "Downloading media",
    "preparing": "Reading media",
    "detecting": "Detecting spoken language",
    "loading_model": "Loading model",
    "transcribing": "Transcribing",
    "saving": "Saving to library",
    "done": "Done",
    "error": "Failed",
    "cancelled": "Cancelled",
}


class JobValidationError(ValueError):
    pass


def _pack_meta(pack_id: str) -> dict:
    return next((p for p in PACKS if p["id"] == pack_id), {"id": pack_id, "name": pack_id, "short": pack_id, "file": pack_id + ".tzf"})


def _language_label(engine: TinyASREngine, code: str) -> str:
    for p in PACKS:
        for l in p["languages"]:
            if l["code"].lower() == (code or "").lower():
                return l["label"]
    return code or ""


class JobManager:
    def __init__(self, engine: TinyASREngine, library: Library, tmp_dir: Path, data_dir: Path):
        self.engine = engine
        self.library = library
        self.tmp_dir = Path(tmp_dir)
        self.data_dir = Path(data_dir)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, dict] = {}
        self._lock = threading.RLock()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._worker = threading.Thread(target=self._run_worker, name="tinyasr-worker", daemon=True)
        self._worker.start()
        self._cleanup_orphans()

    # ------------------------------------------------------------- job store
    def _cleanup_orphans(self) -> None:
        """Remove media files that no library entry references (e.g. from crashes)."""
        try:
            referenced = set()
            with self.library._lock, self.library._connect() as con:
                for row in con.execute("SELECT media_id FROM entries WHERE media_id IS NOT NULL").fetchall():
                    referenced.add(row["media_id"])
            now = time.time()
            for p in self.library.media_dir.iterdir():
                if p.is_file() and p.stem not in referenced:
                    try:
                        if now - p.stat().st_mtime < 3600:
                            continue  # leave very recent files alone (another instance may be using them)
                        p.unlink()
                    except OSError:
                        pass
            for p in self.tmp_dir.iterdir():
                try:
                    if now - p.stat().st_mtime < 3600:
                        continue
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    def _new_job(self, source: dict, options: dict) -> dict:
        job_id = uuid.uuid4().hex[:12]
        ts = now_iso()
        job = {
            "id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": 0.0,
            "message": "",
            "title": options.get("title") or "",
            "source": source,
            "options": options,
            "language": options.get("language") or "auto",
            "resolved_language": None,
            "language_label": None,
            "pack": None,
            "pack_name": None,
            "detected": None,
            "duration": None,
            "position_sec": 0.0,
            "partial": None,
            "result": None,
            "stats": {},
            "media": None,
            "thumbnail": None,
            "entry_id": None,
            "error": None,
            "created_at": ts,
            "updated_at": ts,
            "started_at": None,
            "finished_at": None,
            "_cancel": threading.Event(),
            "_upload_path": None,
            "_source_path": None,
            "_filename": None,
        }
        return job

    def _update(self, job: dict, **kw) -> None:
        with self._lock:
            job.update(kw)
            job["updated_at"] = now_iso()

    def public_job(self, job: dict) -> dict:
        with self._lock:
            d = {k: v for k, v in job.items() if not k.startswith("_")}
            # queue position
            if d["status"] == "queued":
                pos = 0
                for other in self._jobs.values():
                    if other["id"] == d["id"]:
                        break
                    if other["status"] in ("queued",):
                        pos += 1
                d["queue_position"] = pos
            else:
                d["queue_position"] = 0
            if d.get("media"):
                media = d["media"]
                d["media_url"] = f"/api/media/{media['media_id']}"
                d["media"] = {k: media[k] for k in ("media_id", "filename", "mime", "size", "is_video") if k in media}
            return json.loads(json.dumps(d, ensure_ascii=False))

    # ----------------------------------------------------------- validation
    def _clean_options(self, raw: Optional[dict]) -> dict:
        raw = raw or {}
        language = str(raw.get("language") or "auto").strip()
        if language != "auto":
            # resolve now so invalid codes fail immediately
            self.engine.resolve_language(language)
        else:
            if not self.engine.auto_candidates():
                raise JobValidationError("No installed language models are available. Run scripts/setup.sh first.")
        try:
            beam = int(raw.get("beam") or 4)
        except Exception:
            beam = 4
        beam = max(1, min(8, beam))
        paragraph = bool(raw.get("paragraph", True))
        autosave = bool(raw.get("autosave", True))
        title = str(raw.get("title") or "").strip()[:200]
        ctx_raw = raw.get("context") if isinstance(raw.get("context"), dict) else {}
        try:
            score = float(ctx_raw.get("score") if ctx_raw.get("score") not in (None, "") else 0.0)
        except Exception:
            score = 0.0
        score = max(0.0, min(5.0, score))
        context = {
            "title": str(ctx_raw.get("title") or "").strip()[:2000],
            "description": str(ctx_raw.get("description") or "").strip()[:2000],
            "caption": str(ctx_raw.get("caption") or "").strip()[:2000],
            "score": score,
        }
        if not any(context[k] for k in ("title", "description", "caption")):
            context = None
        return {
            "language": language, "beam": beam, "paragraph": paragraph, "autosave": autosave,
            "title": title, "context": context,
        }

    # ---------------------------------------------------------- job creation
    def create_url_job(self, body: dict) -> dict:
        source = body.get("source") if isinstance(body.get("source"), dict) else {}
        url = str(source.get("url") or body.get("url") or "").strip()
        if not url:
            raise JobValidationError("Paste a video or audio link first")
        if len(url) > 2000:
            raise JobValidationError("That link is too long")
        try:
            audio_utils._check_url_safety(url)
        except AudioError as e:
            raise JobValidationError(str(e))
        options = self._clean_options(body.get("options"))
        job = self._new_job({"type": "url", "url": url, "name": None}, options)
        job["_tmp"] = str(self.tmp_dir / job["id"])
        with self._lock:
            self._jobs[job["id"]] = job
        self._queue.put(job["id"])
        return self.public_job(job)

    def create_upload_job(self, body: dict, filename: str) -> tuple[dict, Path]:
        filename = (filename or "upload").strip().replace("\x00", "")
        filename = Path(filename).name[:180] or "upload"
        ext = Path(filename).suffix.lower()
        if ext and ext not in audio_utils.MEDIA_EXTS:
            raise JobValidationError(f"Unsupported file type '{ext}'. Try an audio or video file (mp3, wav, m4a, mp4, mov, webm…).")
        options = self._clean_options(body.get("options"))
        job = self._new_job({"type": "upload", "url": None, "name": filename}, options)
        up_path = self.tmp_dir / f"{job['id']}.upload"
        job["_upload_path"] = str(up_path)
        job["_filename"] = filename
        job["status"] = "awaiting_upload"
        job["stage"] = "awaiting_upload"
        job["message"] = "Uploading file…"
        with self._lock:
            self._jobs[job["id"]] = job
        return self.public_job(job), up_path

    def finish_upload(self, job_id: str, src_file, content_length: Optional[int]) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] != "awaiting_upload":
                raise JobValidationError("This upload is no longer accepting data")
            up_path = Path(job["_upload_path"])
        limit = MAX_UPLOAD_MB * 1024 * 1024
        if content_length and content_length > limit:
            self._update(job, status="error", stage="error", error=f"File is larger than the {MAX_UPLOAD_MB} MB limit")
            raise JobValidationError(f"File is larger than the {MAX_UPLOAD_MB} MB limit")
        written = 0
        remaining = int(content_length)
        try:
            with open(up_path, "wb") as out:
                while remaining > 0:
                    chunk = src_file.read(min(256 * 1024, remaining))
                    if not chunk:
                        raise JobValidationError("Upload ended before all bytes arrived")
                    written += len(chunk)
                    remaining -= len(chunk)
                    if written > limit:
                        raise JobValidationError(f"File is larger than the {MAX_UPLOAD_MB} MB limit")
                    out.write(chunk)
        except JobValidationError as e:
            try:
                up_path.unlink()
            except OSError:
                pass
            self._update(job, status="error", stage="error", error=str(e))
            raise
        except Exception as e:
            try:
                up_path.unlink()
            except OSError:
                pass
            self._update(job, status="error", stage="error", error=f"Upload failed: {e}")
            raise JobValidationError(f"Upload failed: {e}")
        if written == 0:
            self._update(job, status="error", stage="error", error="Uploaded file is empty")
            raise JobValidationError("Uploaded file is empty")
        self._update(job, status="queued", stage="queued", message="Queued")
        self._queue.put(job_id)
        return self.public_job(job)

    def get_job(self, job_id: str) -> Optional[dict]:
        with self._lock:
            job = self._jobs.get(job_id)
            return self.public_job(job) if job else None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)
            return [self.public_job(j) for j in jobs[:25]]

    def cancel_job(self, job_id: str) -> Optional[dict]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            job["_cancel"].set()
            if job["status"] in ("awaiting_upload", "queued"):
                self._mark_cancelled(job, cleanup_upload=True)
            return self.public_job(job)

    def delete_job(self, job_id: str) -> bool:
        """Forget a finished job; removes unsaved media and temp files."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            if job["status"] in ("queued", "downloading", "preparing", "detecting", "loading_model", "transcribing", "saving", "awaiting_upload"):
                job["_cancel"].set()
                return False
            entry_id = job.get("entry_id")
            media = job.get("media")
            job_path = job.get("_tmp")
        if media and not entry_id:
            rec = self.library.get_media_record(media["media_id"])
            if not rec:
                p = self.library.media_path(media["media_id"])
                if p:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        if job_path:
            shutil.rmtree(job_path, ignore_errors=True)
        with self._lock:
            self._jobs.pop(job_id, None)
        return True

    def save_job_to_library(self, job_id: str, overrides: Optional[dict] = None) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] != "done" or not job.get("result"):
                raise JobValidationError("Only completed transcriptions can be saved")
            if job.get("entry_id"):
                existing = self.library.get_entry(job["entry_id"])
                if existing:
                    return existing
            job_copy = json.loads(json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False))
            entry = self._create_entry_from_job(job_copy, overrides or {})
            job["entry_id"] = entry["id"]
            return entry

    # --------------------------------------------------------------- worker
    def _run_worker(self) -> None:
        while True:
            job_id = self._queue.get()
            with self._lock:
                job = self._jobs.get(job_id)
            if not job:
                continue
            if job["_cancel"].is_set():
                self._mark_cancelled(job, cleanup_upload=True)
                continue
            try:
                self._process(job)
            except DownloadCancelled:
                self._mark_cancelled(job)
            except (AudioError, EngineError, JobValidationError) as e:
                self._mark_error(job, str(e))
            except Exception as e:  # unexpected bug: still fail gracefully
                import traceback
                traceback.print_exc()
                self._mark_error(job, f"Unexpected error: {e}")

    def _mark_cancelled(self, job: dict, cleanup_upload: bool = False) -> None:
        media = job.get("media")
        if media and not job.get("entry_id"):
            if not self.library.get_media_record(media["media_id"]):
                p = self.library.media_path(media["media_id"])
                if p:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        tmp = job.get("_tmp")
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        up = job.get("_upload_path")
        if cleanup_upload and up:
            try:
                Path(up).unlink()
            except OSError:
                pass
        self._update(job, status="cancelled", stage="cancelled", message="Cancelled", finished_at=now_iso(), error=None)

    def _mark_error(self, job: dict, message: str) -> None:
        media = job.get("media")
        if media and not job.get("entry_id"):
            if not self.library.get_media_record(media["media_id"]):
                p = self.library.media_path(media["media_id"])
                if p:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        tmp = job.get("_tmp")
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        self._update(job, status="error", stage="error", error=message, message="", finished_at=now_iso())

    def _check_cancel(self, job: dict) -> None:
        if job["_cancel"].is_set():
            raise DownloadCancelled("Cancelled")

    def _process(self, job: dict) -> None:
        t_all = time.time()
        self._update(job, status="processing", started_at=now_iso(), progress=0.02)
        options = job["options"]
        source = job["source"]
        tmp_dir = Path(job.get("_tmp") or (self.tmp_dir / job["id"]))
        tmp_dir.mkdir(parents=True, exist_ok=True)
        job["_tmp"] = str(tmp_dir)

        # ---------------------------------------------------- acquire media
        title = options.get("title") or ""
        thumbnail = None
        if source["type"] == "upload":
            self._update(job, stage="preparing", message="Reading uploaded file…", progress=0.08)
            src_path = Path(job["_upload_path"])
            filename = job["_filename"] or "upload"
            if not title:
                title = Path(filename).stem.replace("_", " ").replace("-", " ").strip() or "Uploaded media"
            meta = {"source_name": filename}
        else:
            self._update(job, stage="downloading", message="Fetching media from link…", progress=0.04)
            last = [0.0]

            def on_dl(p: float) -> None:
                now = time.time()
                if now - last[0] > 0.2 or p >= 1.0:
                    last[0] = now
                    # map download progress into 0.04..0.38
                    self._update(job, progress=0.04 + 0.34 * max(0.0, min(1.0, p)), message=f"Downloading media… {int(p*100)}%")

            def on_tool(name: str) -> None:
                self._update(job, message=f"Downloading media via {name}…")

            meta = audio_utils.download_media(
                source["url"], tmp_dir, on_progress=on_dl, cancel_event=job["_cancel"], on_tool=on_tool,
            )
            self._check_cancel(job)
            src_path = Path(meta["path"])
            filename = meta.get("filename") or src_path.name
            thumbnail = meta.get("thumbnail")
            if not title:
                title = meta.get("title") or Path(filename).stem or "Linked media"
            source["name"] = meta.get("title") or filename

        # validate & probe
        self._update(job, stage="preparing", message="Reading media…", progress=0.40, thumbnail=thumbnail)
        size = src_path.stat().st_size
        if size < 512:
            raise AudioError("The media file looks empty or unreadable")
        duration = audio_utils.probe_duration(src_path)
        if meta.get("duration") and (not duration or duration <= 0):
            duration = float(meta["duration"])
        if not duration or duration <= 0:
            raise AudioError("Could not read the media duration. Is this a valid audio or video file?")
        if duration > MAX_DURATION_SEC:
            raise AudioError(f"Media is {duration/60:.0f} minutes long; the demo limit is {int(MAX_DURATION_SEC/60)} minutes")
        mime = audio_utils.media_mime_for(src_path if src_path.suffix.lower() in audio_utils.MEDIA_EXTS else filename)
        is_video = mime.startswith("video/")
        # move into library media storage
        stored = self.library.store_media(src_path, filename, mime)
        media = {
            "media_id": stored["media_id"], "filename": filename, "mime": mime, "size": stored["media_size"],
            "path": stored["media_path"], "is_video": is_video,
        }
        self._update(job, media=media, duration=round(duration, 2), title=title, progress=0.42)
        self._check_cancel(job)

        # ------------------------------------------------------------ audio
        pcm_iter = audio_utils.pcm_stream(media["path"], cancel_event=job["_cancel"], chunk_seconds=5.0)

        def checked(it):
            for ch in it:
                self._check_cancel(job)
                yield ch

        pcm_iter = checked(pcm_iter)

        # ---------------------------------------------------------- language
        language = options["language"]
        detected = None
        if language == "auto":
            self._update(job, stage="detecting", message="Detecting spoken language…", progress=0.44)
            head_chunks: list[bytes] = []
            head_samples = 0
            max_head = 60 * SAMPLE_RATE * 4
            for ch in pcm_iter:
                head_chunks.append(ch)
                head_samples += len(ch) // 4
                if head_samples >= 60 * SAMPLE_RATE:
                    break
                if head_samples >= duration * SAMPLE_RATE:
                    break
            pcm_iter = itertools.chain(head_chunks, pcm_iter)
            pcm_arr = array("f")
            for ch in head_chunks:
                pcm_arr.frombytes(ch[: len(ch) - (len(ch) % 4)])
            if sys.byteorder != "little":
                pcm_arr.byteswap()
            try:
                detected = self.engine.detect_language(pcm_arr)
            except Exception as e:
                detected = {"lang": None, "p": 0.0, "top": [], "speech_sec": 0.0, "error": str(e)}
            lang_code = detected.get("lang") if detected else None
            if not lang_code:
                # fall back to the first installed auto language (prefer English)
                cands = [c.strip() for c in self.engine.auto_candidates().split(",") if c.strip()]
                lang_code = "en" if "en" in cands else (cands[0] if cands else "en")
                if detected is not None:
                    detected["fallback"] = True
            pack_id, lang_code = self.engine.resolve_language(lang_code)
            self._update(job, detected=detected, resolved_language=lang_code, language_label=_language_label(self.engine, lang_code),
                         pack=pack_id, pack_name=_pack_meta(pack_id)["name"])
        else:
            pack_id, lang_code = self.engine.resolve_language(language)
            self._update(job, resolved_language=lang_code, language_label=_language_label(self.engine, lang_code),
                         pack=pack_id, pack_name=_pack_meta(pack_id)["name"])

        # ------------------------------------------------------ transcription
        self._update(job, stage="transcribing", message=f"Transcribing in {_language_label(self.engine, lang_code)}…", progress=0.46)
        t_tr = time.time()
        all_words: list[dict] = []
        partial_state = {"last": 0.0}

        def on_progress(done: float, pos: float) -> None:
            p = 0.46 + 0.50 * max(0.0, min(1.0, done))
            self._update(job, progress=round(p, 4), position_sec=round(pos, 2))

        def on_words(new_words: list[dict]) -> None:
            all_words.extend(new_words)
            now = time.time()
            if now - partial_state["last"] > 0.35:
                partial_state["last"] = now
                segs, text = build_segments(all_words)
                self._update(job, partial={"segments": segs, "text": text, "word_count": len(all_words)})

        result = self.engine.transcribe(
            pcm_iter, duration, lang_code, pack_id,
            beam=options["beam"], paragraph=options["paragraph"], context=options.get("context"),
            on_progress=on_progress, on_words=on_words,
        )
        self._check_cancel(job)
        tr_elapsed = max(0.001, time.time() - t_tr)
        elapsed = max(0.001, time.time() - t_all)

        # build result payload (drop raw words duplication from segments to keep payload lean but keep words)
        result_public = {
            "text": result["text"],
            "segments": result["segments"],
            "words": result["words"],
            "language": result["language"],
            "language_label": _language_label(self.engine, result["language"]),
            "pack": pack_id,
            "pack_name": _pack_meta(pack_id)["name"],
            "beam": options["beam"],
            "paragraphs": options["paragraph"],
        }
        stats = {
            "audio_sec": round(duration, 2),
            "transcribe_sec": round(tr_elapsed, 3),
            "total_sec": round(elapsed, 3),
            "speed_x": round(duration / tr_elapsed, 1),
            "threads": self.engine.threads,
            "beam": options["beam"],
            "paragraphs": options["paragraph"],
            "words": len(result["words"]),
            "context_used": bool(options.get("context")) and int(options.get("beam") or 4) > 1,
            "detected_language": detected.get("lang") if detected else None,
            "detected_p": detected.get("p") if detected else None,
        }
        self._update(job, stage="saving", message="Saving…", progress=0.98, result=result_public, stats=stats,
                     resolved_language=result["language"], language_label=_language_label(self.engine, result["language"]),
                     position_sec=round(duration, 2))

        # -------------------------------------------------------------- save
        if options.get("autosave", True):
            job_snapshot = json.loads(json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False))
            entry = self._create_entry_from_job(job_snapshot, {})
            self._update(job, entry_id=entry["id"])
        self._update(job, status="done", stage="done", progress=1.0, message="Done", finished_at=now_iso(), partial=None)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    def _create_entry_from_job(self, job: dict, overrides: dict) -> dict:
        options = job.get("options") or {}
        result = job.get("result") or {}
        media = job.get("media") or {}
        stats = job.get("stats") or {}
        source = job.get("source") or {}
        title = overrides.get("title") or options.get("title") or job.get("title") or "Untitled transcript"
        entry_data = {
            "title": title,
            "source_type": source.get("type"),
            "source_url": source.get("url"),
            "source_name": source.get("name"),
            "source_meta": {
                "thumbnail": job.get("thumbnail"),
                "detected": job.get("detected"),
                "uploader": None,
            },
            "language": result.get("language") or job.get("resolved_language"),
            "language_label": result.get("language_label") or job.get("language_label"),
            "model_pack": result.get("pack") or job.get("pack"),
            "model_name": result.get("pack_name") or job.get("pack_name"),
            "duration": job.get("duration"),
            "beam": options.get("beam"),
            "paragraphs": options.get("paragraph", True),
            "transcript": result.get("text") or "",
            "segments": result.get("segments") or [],
            "words": result.get("words") or [],
            "tags": overrides.get("tags") or [],
            "reaction": overrides.get("reaction") or "",
            "notes": overrides.get("notes") or "",
            "stats": stats,
        }
        media_arg = None
        if media.get("media_id"):
            media_arg = {
                "media_id": media["media_id"], "media_filename": media.get("filename"),
                "media_mime": media.get("mime"), "media_size": media.get("size"),
            }
        return self.library.create_entry(entry_data, media=media_arg)
