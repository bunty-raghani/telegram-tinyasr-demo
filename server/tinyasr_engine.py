"""ctypes binding for the native tinyasr library (GPL-3.0-or-later).

The shared library is built from the upstream Rust source with the C API
feature enabled (see scripts/setup.sh).  Audio is always mono 16 kHz float32.
"""
from __future__ import annotations

import json
import ctypes
import os
import platform
import subprocess
import sys
import threading
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS_DIR = ROOT / "models"
DEFAULT_LIB_DIRS = [
    ROOT / "vendor" / "tinyasr" / "target" / "release",
    ROOT / "vendor" / "tinyasr" / "target" / "debug",
    ROOT / "native",
]

# Installed model packs.  Only English and Hindi packs are downloaded by default.
PACKS = [
    {
        "id": "en-ru-uk",
        "file": "en-ru-uk.tzf",
        "name": "English, Russian, Ukrainian",
        "short": "EN · RU · UK",
        "download_mb": 33.4,
        "languages": [
            {"code": "en", "label": "English", "auto": True},
            {"code": "ru", "label": "Russian", "auto": True},
            {"code": "uk", "label": "Ukrainian", "auto": True},
        ],
    },
    {
        "id": "hi-mr-ur",
        "file": "hi-mr-ur.tzf",
        "name": "Hindi, Marathi, Urdu",
        "short": "HI · MR · UR",
        "download_mb": 31.8,
        "languages": [
            {"code": "hi", "label": "Hindi (Hinglish-friendly)", "auto": True},
            {"code": "hi-Deva", "label": "Hindi (Devanagari only)"},
            {"code": "mr", "label": "Marathi", "auto": True},
            {"code": "mr-Deva", "label": "Marathi (Devanagari only)"},
            {"code": "ur", "label": "Urdu", "auto": True},
        ],
    },
]

SAMPLE_RATE = 16000
DEFAULT_THREADS = 4


class EngineError(RuntimeError):
    pass


class EngineUnavailable(EngineError):
    pass


def _find_library() -> Optional[Path]:
    env = os.environ.get("TINYASR_LIB")
    if env:
        p = Path(env).expanduser()
        return p if p.exists() else None
    candidates = []
    if sys.platform == "darwin":
        candidates += ["libtinyasr.dylib", "libtinyasr_shim.dylib"]
    elif sys.platform.startswith("win"):
        candidates += ["tinyasr.dll"]
    else:
        candidates += ["libtinyasr.so"]
    for d in DEFAULT_LIB_DIRS:
        for name in candidates:
            p = d / name
            if p.exists():
                return p
    return None


def performance_cores() -> int:
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.perflevel0.physicalcpu"],
            capture_output=True, text=True, timeout=2,
        )
        n = int(out.stdout.strip())
        if n > 0:
            return n
    except Exception:
        pass
    return max(1, min(4, (os.cpu_count() or 2) // 2 or 1))


@dataclass
class PackStatus:
    id: str
    file: str
    name: str
    short: str
    download_mb: float
    installed: bool
    size_bytes: int
    languages: list


class Word(dict):
    """A recognised word: {"text", "start", "end"} and optional "join": True."""


def _join_words(words: Iterable[dict], newline_texts=("\n", "\n\n")) -> str:
    out = []
    for i, w in enumerate(words):
        t = w.get("text", "")
        if t in newline_texts:
            out.append("\n\n" if t == "\n\n" else "\n")
            continue
        if i and not w.get("join"):
            out.append(" ")
        out.append(t)
    return "".join(out)


def build_segments(words: list[dict]) -> tuple[list[dict], str]:
    """Group raw tinyasr words (which include "\\n"/"\\n\\n" join tokens from
    tinypar) into timed segments/paragraphs for display and SRT export."""
    segments: list[dict] = []
    cur: list[dict] = []
    para_next = False
    pending_newline = False

    def flush() -> None:
        nonlocal cur, para_next, pending_newline
        if not cur:
            return
        seg_words = [dict(w) for w in cur if w.get("text") not in ("\n", "\n\n")]
        if not seg_words:
            cur = []
            return
        segments.append({
            "start": round(float(seg_words[0]["start"]), 2),
            "end": round(float(seg_words[-1]["end"]), 2),
            "text": _join_words(seg_words).strip(),
            "para_start": para_next,
            "words": seg_words,
        })
        para_next = False
        pending_newline = False
        cur = []

    for w in words:
        t = w.get("text", "")
        if t in ("\n", "\n\n"):
            flush()
            if t == "\n\n":
                para_next = True
            else:
                pending_newline = True
            continue
        if cur:
            gap = float(w.get("start", 0)) - float(cur[-1].get("end", 0))
            span = float(cur[-1].get("end", 0)) - float(cur[0].get("start", 0))
            ends_sentence = cur[-1].get("text", "").rstrip("\"'”’)]")[-1:] in ".?!।۔"
            if gap >= 1.25 and span >= 1.5:
                flush()
            elif ends_sentence and span >= 14.0:
                flush()
        cur.append(w)
    flush()
    # first segment never needs a leading break
    if segments:
        segments[0]["para_start"] = True
    parts = []
    for i, s in enumerate(segments):
        if i:
            parts.append("\n\n" if s["para_start"] else "\n")
        parts.append(s["text"])
    return segments, "".join(parts)


class TinyASREngine:
    """Thread-safe holder for the native library, model cache and tinylid."""

    def __init__(self, models_dir: Optional[Path] = None, threads: Optional[int] = None):
        self.models_dir = Path(models_dir or os.environ.get("TINYASR_MODELS_DIR") or DEFAULT_MODELS_DIR)
        self.threads = int(threads or os.environ.get("TINYASR_THREADS") or performance_cores())
        self.lib_path = _find_library()
        self.lib = None
        self.load_error: Optional[str] = None
        self.version: Optional[int] = None
        self._models: dict[tuple[str, bool], int] = {}
        self._model_lock = threading.RLock()
        self._lid = None
        self._lid_lock = threading.Lock()
        self._load_native()

    # ------------------------------------------------------------------ native
    def _load_native(self) -> None:
        if self.lib_path is None:
            self.load_error = (
                "libtinyasr shared library not found. Run scripts/setup.sh to build it "
                "(expected at vendor/tinyasr/target/release/libtinyasr.dylib)."
            )
            return
        try:
            lib = ctypes.CDLL(str(self.lib_path))
        except OSError as e:
            self.load_error = f"Could not load {self.lib_path}: {e}"
            return
        c_char_p = ctypes.c_char_p
        c_void_p = ctypes.c_void_p
        c_uint32 = ctypes.c_uint32
        c_int = ctypes.c_int
        c_float = ctypes.c_float
        c_size = ctypes.c_size_t
        c_int32 = ctypes.c_int32
        c_int64 = ctypes.c_int64
        c_double = ctypes.c_double

        lib.tinyasr_version.restype = c_uint32
        lib.tinyasr_version.argtypes = []
        lib.tinyasr_load_file.restype = c_void_p
        lib.tinyasr_load_file.argtypes = [c_char_p, c_char_p, c_char_p, c_size]
        lib.tinyasr_set_para_file.restype = c_int
        lib.tinyasr_set_para_file.argtypes = [c_void_p, c_char_p, c_char_p, c_size]
        lib.tinyasr_free.restype = None
        lib.tinyasr_free.argtypes = [c_void_p]
        lib.tinyasr_chunk_ms.restype = c_uint32
        lib.tinyasr_chunk_ms.argtypes = [c_void_p]
        lib.tinyasr_lang_count.restype = c_uint32
        lib.tinyasr_lang_count.argtypes = [c_void_p]
        lib.tinyasr_lang.restype = c_char_p
        lib.tinyasr_lang.argtypes = [c_void_p, c_uint32]
        lib.tinyasr_set_threads.restype = None
        lib.tinyasr_set_threads.argtypes = [c_void_p, c_uint32]

        lib.tinyasr_file_new.restype = c_void_p
        lib.tinyasr_file_new.argtypes = [c_void_p, c_char_p, c_uint32, c_char_p, c_size]
        lib.tinyasr_file_set_context.restype = None
        lib.tinyasr_file_set_context.argtypes = [c_void_p, c_char_p, c_char_p, c_char_p, c_float]
        lib.tinyasr_file_push.restype = None
        lib.tinyasr_file_push.argtypes = [c_void_p, c_void_p, c_size]
        lib.tinyasr_file_finish.restype = None
        lib.tinyasr_file_finish.argtypes = [c_void_p]
        lib.tinyasr_file_lang.restype = c_char_p
        lib.tinyasr_file_lang.argtypes = [c_void_p]
        lib.tinyasr_file_next.restype = c_char_p
        lib.tinyasr_file_next.argtypes = [c_void_p]
        lib.tinyasr_file_progress.restype = c_float
        lib.tinyasr_file_progress.argtypes = [c_void_p]
        lib.tinyasr_file_position.restype = c_float
        lib.tinyasr_file_position.argtypes = [c_void_p]
        lib.tinyasr_file_free.restype = None
        lib.tinyasr_file_free.argtypes = [c_void_p]

        lib.tinylid_load.restype = c_void_p
        lib.tinylid_load.argtypes = [c_void_p, c_size]
        lib.tinylid_free.restype = None
        lib.tinylid_free.argtypes = [c_void_p]
        lib.tinylid_set_threads.restype = None
        lib.tinylid_set_threads.argtypes = [c_void_p, c_uint32]
        lib.tinylid_set_vad.restype = c_int32
        lib.tinylid_set_vad.argtypes = [c_void_p, c_void_p, c_size]
        lib.tinylid_num_languages.restype = c_uint32
        lib.tinylid_num_languages.argtypes = [c_void_p]
        lib.tinylid_language.restype = c_char_p
        lib.tinylid_language.argtypes = [c_void_p, c_uint32]
        lib.tinylid_speech.restype = c_int64
        lib.tinylid_speech.argtypes = [c_void_p, c_void_p, c_size, c_void_p]
        lib.tinylid_predict.restype = c_int32
        lib.tinylid_predict.argtypes = [c_void_p, c_void_p, c_size, c_uint32, c_int32, c_void_p]
        lib.tinylid_detect.restype = c_int32
        lib.tinylid_detect.argtypes = [c_void_p, c_void_p, c_size, c_char_p, c_char_p, c_size, c_void_p]

        self.lib = lib
        try:
            self.version = int(lib.tinyasr_version())
        except Exception as e:  # pragma: no cover
            self.load_error = f"tinyasr_version failed: {e}"
            self.lib = None

    # ---------------------------------------------------------------- metadata
    def available(self) -> bool:
        return self.lib is not None

    def packs(self) -> list[PackStatus]:
        out = []
        for p in PACKS:
            path = self.models_dir / p["file"]
            out.append(PackStatus(
                id=p["id"], file=p["file"], name=p["name"], short=p["short"],
                download_mb=p["download_mb"], installed=path.exists(),
                size_bytes=path.stat().st_size if path.exists() else 0,
                languages=[dict(l) for l in p["languages"]],
            ))
        return out

    def installed_languages(self) -> list[dict]:
        langs = []
        for p in PACKS:
            if not (self.models_dir / p["file"]).exists():
                continue
            for l in p["languages"]:
                langs.append({**l, "pack": p["id"], "pack_name": p["name"]})
        return langs

    def resolve_language(self, code: str) -> tuple[str, str]:
        """Return (pack_id, canonical_code) for a language code, case-insensitive."""
        for p in PACKS:
            if not (self.models_dir / p["file"]).exists():
                continue
            for l in p["languages"]:
                if l["code"].lower() == (code or "").lower():
                    return p["id"], l["code"]
        raise EngineError(f"Language '{code}' is not available in the installed models")

    def auto_candidates(self) -> str:
        seen, out = set(), []
        for p in PACKS:
            if not (self.models_dir / p["file"]).exists():
                continue
            for l in p["languages"]:
                if l.get("auto") and l["code"].lower() not in seen:
                    seen.add(l["code"].lower())
                    out.append(l["code"])
        return ",".join(out)

    # ------------------------------------------------------------------ models
    def _err_buf(self, n: int = 512):
        return ctypes.create_string_buffer(n)

    def load_model(self, pack_id: str, paragraph: bool = True) -> int:
        if self.lib is None:
            raise EngineUnavailable(self.load_error or "tinyasr is not available")
        key = (pack_id, bool(paragraph))
        with self._model_lock:
            if key in self._models:
                return self._models[key]
            pack = next((p for p in PACKS if p["id"] == pack_id), None)
            if pack is None:
                raise EngineError(f"Unknown model pack: {pack_id}")
            asr = self.models_dir / pack["file"]
            vad = self.models_dir / "silero_vad.onnx"
            para = self.models_dir / "tinypar.tpar"
            if not asr.exists():
                raise EngineError(f"Model file missing: {asr}")
            if not vad.exists():
                raise EngineError(f"VAD file missing: {vad}")
            err = self._err_buf()
            m = self.lib.tinyasr_load_file(str(asr).encode(), str(vad).encode(), err, len(err))
            if not m:
                raise EngineError(err.value.decode("utf-8", "replace") or "failed to load model")
            if paragraph:
                if not para.exists():
                    self.lib.tinyasr_free(m)
                    raise EngineError(f"Paragraph model missing: {para}")
                perr = self._err_buf()
                ok = self.lib.tinyasr_set_para_file(m, str(para).encode(), perr, len(perr))
                if not ok:
                    msg = perr.value.decode("utf-8", "replace") or "tinypar rejected"
                    self.lib.tinyasr_free(m)
                    raise EngineError(msg)
            if self.threads > 1:
                self.lib.tinyasr_set_threads(m, self.threads)
            self._models[key] = m
            return m

    def model_languages(self, pack_id: str, paragraph: bool = True) -> list[str]:
        m = self.load_model(pack_id, paragraph)
        n = self.lib.tinyasr_lang_count(m)
        return [(self.lib.tinyasr_lang(m, i) or b"").decode() for i in range(n)]

    def loaded_models(self) -> list[str]:
        return [f"{p}:{'para' if para else 'plain'}" for p, para in self._models.keys()]

    # ----------------------------------------------------------------- tinylid
    def _lid_handle(self):
        if self.lib is None:
            raise EngineUnavailable(self.load_error or "tinyasr is not available")
        if self._lid is not None:
            return self._lid
        with self._lid_lock:
            if self._lid is not None:
                return self._lid
            lid_path = self.models_dir / "tinylid.bin"
            vad_path = self.models_dir / "silero_vad.onnx"
            if not lid_path.exists():
                raise EngineError(f"tinylid model missing: {lid_path}")
            data = lid_path.read_bytes()
            buf = ctypes.create_string_buffer(data, len(data))
            h = self.lib.tinylid_load(ctypes.cast(buf, ctypes.c_void_p), len(data))
            if not h:
                raise EngineError("tinylid_load failed (invalid tinylid.bin)")
            vad = vad_path.read_bytes()
            vbuf = ctypes.create_string_buffer(vad, len(vad))
            if self.lib.tinylid_set_vad(h, ctypes.cast(vbuf, ctypes.c_void_p), len(vad)) != 0:
                self.lib.tinylid_free(h)
                raise EngineError("tinylid rejected silero_vad.onnx")
            if self.threads > 1:
                self.lib.tinylid_set_threads(h, self.threads)
            self._lid = h
            return h

    def detect_language(self, pcm: array, candidates: Optional[str] = None) -> dict:
        """Spoken language ID on up to 60 s of 16 kHz float32 audio.
        Returns {"lang": "en"|None, "p": float, "top": [{"lang","p"}...], "speech_sec": float}."""
        h = self._lid_handle()
        max_samples = 60 * SAMPLE_RATE
        if len(pcm) > max_samples:
            pcm = pcm[:max_samples]
        n = len(pcm)
        if n == 0:
            return {"lang": None, "p": 0.0, "top": [], "speech_sec": 0.0}
        in_ptr = pcm.buffer_info()[0]
        out_buf = array("f", [0.0]) * n
        out_ptr = out_buf.buffer_info()[0]
        # Filter to speech with Silero VAD first (tinylid hears only speech).
        n_speech = int(self.lib.tinylid_speech(h, in_ptr, n, out_ptr))
        if n_speech <= 0:
            return {"lang": None, "p": 0.0, "top": [], "speech_sec": 0.0}
        # run on a fresh contiguous buffer of just the speech samples
        speech = out_buf[:n_speech]
        sptr = speech.buffer_info()[0]
        num = int(self.lib.tinylid_num_languages(h))
        if num <= 0:
            return {"lang": None, "p": 0.0, "top": [], "speech_sec": n_speech / SAMPLE_RATE}
        probs = array("f", [0.0]) * num
        rc = self.lib.tinylid_predict(h, sptr, n_speech, SAMPLE_RATE, 0, probs.buffer_info()[0])
        top = []
        if rc == 0:
            for i, p in enumerate(probs):
                code = (self.lib.tinylid_language(h, i) or b"").decode("utf-8", "replace")
                top.append({"lang": code, "p": round(float(p), 4)})
            top.sort(key=lambda x: -x["p"])
            top = top[:6]
        cands = (candidates if candidates is not None else self.auto_candidates()) or ""
        lang_out = ctypes.create_string_buffer(32)
        p_out = ctypes.c_float(0.0)
        found = int(self.lib.tinylid_detect(
            h, sptr, n_speech, cands.encode(), lang_out, len(lang_out), ctypes.byref(p_out)
        ))
        lang = lang_out.value.decode() if found == 1 else None
        return {
            "lang": lang,
            "p": round(float(p_out.value), 4) if found == 1 else 0.0,
            "top": top,
            "speech_sec": round(n_speech / SAMPLE_RATE, 1),
        }

    # ------------------------------------------------------------ transcription
    def transcribe(
        self,
        pcm_chunks: Iterable[bytes | array],
        duration: float,
        lang: str,
        pack_id: str,
        beam: int = 4,
        paragraph: bool = True,
        context: Optional[dict] = None,
        on_progress: Optional[Callable[[float, float], None]] = None,
        on_words: Optional[Callable[[list[dict]], None]] = None,
    ) -> dict:
        """Transcribe 16 kHz mono float32 chunks with tinyasr_file_* (full-context).

        pcm_chunks yields raw little-endian f32 bytes (as from ffmpeg f32le) or
        array('f'). Returns words, segments, text, language and stats.
        """
        if self.lib is None:
            raise EngineUnavailable(self.load_error or "tinyasr is not available")
        model = self.load_model(pack_id, paragraph)
        err = self._err_buf()
        beam = max(1, int(beam or 4))
        f = self.lib.tinyasr_file_new(model, lang.encode(), beam, err, len(err))
        if not f:
            raise EngineError(err.value.decode("utf-8", "replace") or "could not start transcription")
        try:
            if context:
                self.lib.tinyasr_file_set_context(
                    f,
                    (context.get("title") or "").encode(),
                    (context.get("description") or "").encode(),
                    (context.get("caption") or "").encode(),
                    float(context.get("score") or 0.0),
                )
            all_words: list[dict] = []
            pending: list[dict] = []
            last_report = 0.0

            def drain() -> None:
                nonlocal pending
                while True:
                    ptr = self.lib.tinyasr_file_next(f)
                    if not ptr:
                        break
                    try:
                        ws = json.loads(ptr.decode("utf-8", "replace"))
                    except Exception:
                        ws = []
                    if not ws:
                        continue
                    all_words.extend(ws)
                    pending.extend(ws)
                if pending and on_words:
                    on_words(pending)
                    pending = []

            for chunk in pcm_chunks:
                if isinstance(chunk, (bytes, bytearray, memoryview)):
                    pcm = array("f")
                    pcm.frombytes(chunk[: len(chunk) - (len(chunk) % 4)])
                    if sys.byteorder != "little":
                        pcm.byteswap()
                else:
                    pcm = chunk
                n = len(pcm)
                if n == 0:
                    continue
                ptr = pcm.buffer_info()[0]
                self.lib.tinyasr_file_push(f, ptr, n)
                drain()
                if on_progress:
                    pos = float(self.lib.tinyasr_file_position(f))
                    done = 0.0
                    if duration > 0:
                        done = max(0.0, min(0.995, pos / duration))
                    now = done
                    if now - last_report > 0.005 or now >= 0.995:
                        last_report = now
                        on_progress(done, pos)
            self.lib.tinyasr_file_finish(f)
            drain()
            resolved_lang = (self.lib.tinyasr_file_lang(f) or b"").decode() or lang
            if on_progress:
                pos = float(self.lib.tinyasr_file_position(f))
                on_progress(1.0, pos if pos > 0 else duration)
            segments, text = build_segments(all_words)
            return {
                "words": all_words,
                "segments": segments,
                "text": text,
                "language": resolved_lang,
                "beam": beam,
                "paragraphs": bool(paragraph),
            }
        finally:
            self.lib.tinyasr_file_free(f)


_engine: Optional[TinyASREngine] = None
_engine_lock = threading.Lock()


def get_engine() -> TinyASREngine:
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = TinyASREngine()
        return _engine
