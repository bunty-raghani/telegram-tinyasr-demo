"""SQLite-backed transcript library (saved transcripts, manual labels, notes)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
CONTENT_COLS = ("transcript", "segments", "words", "tags", "stats", "source_meta")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_entry(row: sqlite3.Row, full: bool = True) -> dict:
    d = dict(row)
    for k in ("segments", "words", "tags", "stats", "source_meta"):
        raw = d.get(k)
        try:
            d[k] = json.loads(raw) if raw else ([] if k in ("segments", "words", "tags") else {})
        except Exception:
            d[k] = [] if k in ("segments", "words", "tags") else {}
    d["has_media"] = bool(d.get("media_id"))
    d["word_count"] = len(d.get("words") or [])
    d["notes"] = d.get("notes") or ""
    d["reaction"] = d.get("reaction") or ""
    if not full:
        d.pop("words", None)
        d.pop("segments", None)
        text = d.get("transcript") or ""
        d["snippet"] = (text[:240] + "…") if len(text) > 240 else text
    return d


class Library:
    def __init__(self, db_path: Path, media_dir: Path):
        self.db_path = Path(db_path)
        self.media_dir = Path(media_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=30)
        con.row_factory = sqlite3.Row
        return con

    def _init(self) -> None:
        with self._lock, self._connect() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS entries (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_type TEXT,
                    source_url TEXT,
                    source_name TEXT,
                    source_meta TEXT,
                    language TEXT,
                    language_label TEXT,
                    model_pack TEXT,
                    model_name TEXT,
                    duration REAL,
                    beam INTEGER,
                    paragraphs INTEGER,
                    transcript TEXT,
                    segments TEXT,
                    words TEXT,
                    tags TEXT,
                    reaction TEXT,
                    notes TEXT,
                    media_id TEXT,
                    media_filename TEXT,
                    media_mime TEXT,
                    media_size INTEGER,
                    stats TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            con.execute("CREATE INDEX IF NOT EXISTS idx_entries_created ON entries(created_at DESC)")
            con.commit()

    # ------------------------------------------------------------------ media
    def store_media(self, src_path: str | Path, filename: str, mime: str) -> dict:
        src = Path(src_path)
        ext = Path(filename).suffix.lower()
        if not ext or len(ext) > 12:
            ext = src.suffix.lower()[:12] or ".bin"
        media_id = uuid.uuid4().hex
        dest = self.media_dir / f"{media_id}{ext}"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        moved = False
        try:
            os.replace(src, dest)
            moved = True
        except OSError:
            import shutil
            shutil.copyfile(src, dest)
        return {
            "media_id": media_id,
            "media_filename": filename,
            "media_mime": mime,
            "media_size": dest.stat().st_size,
            "media_path": str(dest),
            "moved": moved,
        }

    def media_path(self, media_id: str) -> Optional[Path]:
        media_id = "".join(c for c in (media_id or "") if c.isalnum())
        if not media_id:
            return None
        for p in self.media_dir.glob(media_id + ".*"):
            if p.is_file():
                return p
        return None

    def get_media_record(self, media_id: str) -> Optional[dict]:
        with self._lock, self._connect() as con:
            row = con.execute(
                "SELECT media_id, media_filename, media_mime, media_size FROM entries WHERE media_id = ? LIMIT 1",
                (media_id,),
            ).fetchone()
            return dict(row) if row else None

    # ---------------------------------------------------------------- entries
    def create_entry(self, data: dict, media: Optional[dict] = None) -> dict:
        entry_id = data.get("id") or uuid.uuid4().hex[:12]
        ts = now_iso()
        media = media or {}
        cols = {
            "id": entry_id,
            "title": (data.get("title") or "Untitled transcript").strip()[:200],
            "source_type": data.get("source_type") or "upload",
            "source_url": data.get("source_url"),
            "source_name": data.get("source_name"),
            "source_meta": json.dumps(data.get("source_meta") or {}, ensure_ascii=False),
            "language": data.get("language"),
            "language_label": data.get("language_label"),
            "model_pack": data.get("model_pack"),
            "model_name": data.get("model_name"),
            "duration": data.get("duration"),
            "beam": data.get("beam"),
            "paragraphs": 1 if data.get("paragraphs", True) else 0,
            "transcript": data.get("transcript") or data.get("text") or "",
            "segments": json.dumps(data.get("segments") or [], ensure_ascii=False),
            "words": json.dumps(data.get("words") or [], ensure_ascii=False),
            "tags": json.dumps(data.get("tags") or [], ensure_ascii=False),
            "reaction": data.get("reaction") or "",
            "notes": data.get("notes") or "",
            "media_id": media.get("media_id"),
            "media_filename": media.get("media_filename"),
            "media_mime": media.get("media_mime"),
            "media_size": media.get("media_size"),
            "stats": json.dumps(data.get("stats") or {}, ensure_ascii=False),
            "created_at": ts,
            "updated_at": ts,
        }
        with self._lock, self._connect() as con:
            placeholders = ",".join("?" for _ in cols)
            con.execute(f"INSERT INTO entries ({','.join(cols.keys())}) VALUES ({placeholders})", list(cols.values()))
            con.commit()
            row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row, full=True)

    def list_entries(self, q: str = "", language: str = "", tag: str = "", reaction: str = "",
                     limit: int = 100, offset: int = 0) -> dict:
        where, params = [], []
        if q:
            like = f"%{q.strip()}%"
            where.append("(title LIKE ? OR transcript LIKE ? OR notes LIKE ? OR source_name LIKE ? OR tags LIKE ?)")
            params += [like, like, like, like, like]
        if language:
            where.append("(language = ? OR language LIKE ?)")
            params += [language, language + "-%"]
        if tag:
            where.append("tags LIKE ?")
            params.append(f'%"{tag}"%')
        if reaction:
            where.append("reaction = ?")
            params.append(reaction)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock, self._connect() as con:
            total = con.execute(f"SELECT COUNT(*) AS n FROM entries{clause}", params).fetchone()["n"]
            rows = con.execute(
                f"SELECT * FROM entries{clause} ORDER BY datetime(created_at) DESC, rowid DESC LIMIT ? OFFSET ?",
                params + [int(limit), int(offset)],
            ).fetchall()
            items = [_row_to_entry(r, full=False) for r in rows]
            all_tags = [r["tags"] for r in con.execute("SELECT tags FROM entries").fetchall()]
            tags: set[str] = set()
            for raw in all_tags:
                try:
                    tags.update(json.loads(raw) if raw else [])
                except Exception:
                    pass
            langs = [r["language"] for r in con.execute("SELECT DISTINCT language FROM entries WHERE language IS NOT NULL").fetchall()]
            return {"items": items, "total": total, "tags": sorted(tags), "languages": sorted(set(langs))}

    def get_entry(self, entry_id: str) -> Optional[dict]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row, full=True) if row else None

    def update_entry(self, entry_id: str, patch: dict) -> Optional[dict]:
        allowed = {"title", "tags", "reaction", "notes", "transcript"}
        sets, params = [], []
        for k in allowed:
            if k not in patch:
                continue
            v = patch[k]
            if k == "title":
                v = (str(v or "").strip() or "Untitled transcript")[:200]
            elif k == "tags":
                if not isinstance(v, list):
                    v = []
                cleaned = []
                for t in v:
                    t = str(t).strip()[:40]
                    if t and t not in cleaned:
                        cleaned.append(t)
                v = json.dumps(cleaned[:20], ensure_ascii=False)
            elif k == "reaction":
                v = str(v or "").strip()[:16]
            elif k == "notes":
                v = str(v or "")[:5000]
            elif k == "transcript":
                v = str(v or "")
            sets.append(f"{k} = ?")
            params.append(v)
        if not sets:
            return self.get_entry(entry_id)
        sets.append("updated_at = ?")
        params.append(now_iso())
        params.append(entry_id)
        with self._lock, self._connect() as con:
            con.execute(f"UPDATE entries SET {', '.join(sets)} WHERE id = ?", params)
            con.commit()
            row = con.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row, full=True) if row else None

    def delete_entry(self, entry_id: str) -> bool:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT media_id FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                return False
            con.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
            con.commit()
            media_id = row["media_id"]
            still = con.execute("SELECT COUNT(*) AS n FROM entries WHERE media_id = ?", (media_id,)).fetchone()["n"] if media_id else 0
        if media_id and not still:
            p = self.media_path(media_id)
            if p:
                try:
                    p.unlink()
                except OSError:
                    pass
        return True

    def stats(self) -> dict:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT COUNT(*) AS n, COALESCE(SUM(duration),0) AS dur FROM entries").fetchone()
            return {"entries": row["n"], "total_duration": round(row["dur"] or 0.0, 1)}
