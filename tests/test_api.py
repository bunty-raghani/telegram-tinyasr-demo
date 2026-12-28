"""End-to-end API tests for TinyASR Studio (stdlib unittest, no extra deps).

Run:  python3 -m unittest discover -s tests -v
Optional live YouTube test:  TINYASR_TEST_YOUTUBE=1 python3 -m unittest tests.test_api -v
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EN_SAMPLE = ROOT / "web" / "samples" / "en-sample.wav"
HI_SAMPLE = ROOT / "web" / "samples" / "hi-sample.wav"
LIB_CANDIDATES = [
    ROOT / "vendor" / "tinyasr" / "target" / "release" / "libtinyasr.dylib",
    ROOT / "vendor" / "tinyasr" / "target" / "release" / "libtinyasr.so",
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _has(name: str) -> bool:
    return shutil.which(name) is not None or (ROOT / ".venv" / "bin" / name).exists()


def _prereqs_ok() -> tuple[bool, str]:
    if not any(p.exists() for p in LIB_CANDIDATES):
        return False, "libtinyasr shared library missing — run scripts/setup.sh"
    for f in ("en-ru-uk.tzf", "hi-mr-ur.tzf", "silero_vad.onnx", "tinypar.tpar", "tinylid.bin"):
        if not (ROOT / "models" / f).exists():
            return False, f"models/{f} missing — run scripts/setup.sh"
    if not EN_SAMPLE.exists() or not HI_SAMPLE.exists():
        return False, "sample audio files missing"
    if not _has("ffmpeg") or not _has("ffprobe"):
        return False, "ffmpeg/ffprobe not installed"
    return True, ""


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


class StudioAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, why = _prereqs_ok()
        if not ok:
            raise unittest.SkipTest(why)
        cls.tmp = Path(tempfile.mkdtemp(prefix="tinyasr-studio-test-"))
        cls.data_dir = cls.tmp / "data"
        cls.static_dir = cls.tmp / "static"
        cls.static_dir.mkdir(parents=True)
        # Build a small MP3 and MP4 from the English sample for direct-URL tests
        shutil.copyfile(EN_SAMPLE, cls.static_dir / "hello.wav")
        ffmpeg = shutil.which("ffmpeg") or str(ROOT / ".venv" / "bin" / "ffmpeg")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(EN_SAMPLE), "-ac", "1", "-ar", "44100", "-b:a", "96k",
                        str(cls.static_dir / "clip.mp3")], check=True)
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(EN_SAMPLE), "-f", "lavfi", "-i",
                        "color=c=0x102a2b:s=640x360:r=10", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "96k", str(cls.static_dir / "clip.mp4")], check=True)
        # a ~2.8 minute file used to test cancelling an actively running transcription
        subprocess.run([ffmpeg, "-y", "-v", "error", "-stream_loop", "11", "-i", str(EN_SAMPLE), "-c", "copy",
                        str(cls.static_dir / "long.wav")], check=True)

        cls.static_port = _free_port()
        handler = functools.partial(QuietHandler, directory=str(cls.static_dir))
        cls.static_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", cls.static_port), handler)
        threading.Thread(target=cls.static_httpd.serve_forever, daemon=True).start()

        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        env = os.environ.copy()
        env.update({
            "TINYASR_DATA_DIR": str(cls.data_dir),
            "TINYASR_QUIET": "1",
            "TINYASR_ALLOW_LOCAL_URLS": "1",
            "TINYASR_NO_BROWSER": "1",
        })
        cls.log_path = cls.tmp / "server.log"
        cls.log_file = open(cls.log_path, "w")
        cls.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server" / "app.py"), "--port", str(cls.port), "--no-browser"],
            cwd=str(ROOT), env=env, stdout=cls.log_file, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/api/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                if cls.proc.poll() is not None:
                    raise RuntimeError("server exited early:\n" + cls.log_path.read_text())
                time.sleep(0.2)
        else:
            raise RuntimeError("server did not start:\n" + cls.log_path.read_text())

    @classmethod
    def tearDownClass(cls):
        try:
            cls.proc.terminate()
            cls.proc.wait(timeout=8)
        except Exception:
            cls.proc.kill()
        cls.log_file.close()
        cls.static_httpd.shutdown()
        cls.static_httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def request(self, method: str, path: str, body=None, headers=None, raw: bytes | None = None, timeout=60):
        headers = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = r.read()
                ctype = r.headers.get("Content-Type", "")
                try:
                    return r.status, (json.loads(payload) if "json" in ctype else payload), dict(r.headers)
                except json.JSONDecodeError:
                    return r.status, payload, dict(r.headers)
        except urllib.error.HTTPError as e:
            payload = e.read()
            e.close()
            try:
                return e.code, json.loads(payload), dict(e.headers)
            except Exception:
                return e.code, payload, dict(e.headers)

    def upload_job(self, filename: str, content: bytes, options: dict | None = None, expect_status: int = 200):
        status, data, _ = self.request("POST", "/api/jobs", {
            "source": {"type": "upload", "filename": filename},
            "options": options or {},
        })
        self.assertEqual(status, expect_status, data)
        if expect_status != 200:
            return data
        job_id = data["job"]["id"]
        status, data, _ = self.request("PUT", data["upload_url"], raw=content,
                                       headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200, data)
        return data["job"]

    def wait_job(self, job_id: str, timeout: float = 90.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, data, _ = self.request("GET", f"/api/jobs/{job_id}")
            self.assertEqual(status, 200, data)
            job = data["job"]
            if job["status"] in ("done", "error", "cancelled"):
                return job
            time.sleep(0.15)
        self.fail(f"job {job_id} did not finish in {timeout}s")

    def url_job(self, url: str, options: dict | None = None, expect_status: int = 200):
        status, data, _ = self.request("POST", "/api/jobs", {"source": {"type": "url", "url": url}, "options": options or {}})
        self.assertEqual(status, expect_status, data)
        return data if expect_status != 200 else self.wait_job(data["job"]["id"], timeout=120)

    # ------------------------------------------------------------------ tests
    def test_01_status(self):
        status, data, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["engine"]["available"], data["engine"])
        self.assertEqual(data["engine"]["version"], 10)
        packs = {p["id"]: p for p in data["packs"]}
        self.assertTrue(packs["en-ru-uk"]["installed"])
        self.assertTrue(packs["hi-mr-ur"]["installed"])
        codes = [l["code"] for l in data["languages"]]
        for c in ("en", "hi", "hi-Deva", "mr", "ur", "ru", "uk"):
            self.assertIn(c, codes)
        self.assertIn("en", data["auto_candidates"])
        self.assertIn("hi", data["auto_candidates"])
        self.assertTrue(data["tools"]["ffmpeg"])
        self.assertFalse(data["features"]["emotion_detection"])

    def test_02_english_upload_auto_save_library_and_media(self):
        job = self.upload_job("en-sample.wav", EN_SAMPLE.read_bytes(), {"language": "auto", "beam": 4, "autosave": True})
        job = self.wait_job(job["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["detected"]["lang"], "en")
        self.assertGreater(job["detected"]["p"], 0.5)
        self.assertEqual(job["resolved_language"], "en")
        res = job["result"]
        self.assertIn("Tiny ASR", res["text"])
        self.assertGreaterEqual(len(res["words"]), 20)
        self.assertGreaterEqual(len(res["segments"]), 1)
        self.assertGreater(job["stats"]["speed_x"], 1.0)
        self.assertTrue(job["entry_id"])
        entry_id = job["entry_id"]
        media_id = job["media"]["media_id"]

        status, data, _ = self.request("GET", f"/api/entries/{entry_id}")
        self.assertEqual(status, 200)
        entry = data["entry"]
        self.assertEqual(entry["language"], "en")
        self.assertIn("Tiny ASR", entry["transcript"])
        self.assertTrue(entry["has_media"])
        self.assertEqual(entry["media_id"], media_id)

        # media full + range requests
        status, body, headers = self.request("GET", f"/api/media/{media_id}")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertEqual(len(body), EN_SAMPLE.stat().st_size)
        status, body, headers = self.request("GET", f"/api/media/{media_id}", headers={"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 100)
        self.assertTrue(headers.get("Content-Range", "").startswith("bytes 0-99/"))
        status, _, headers = self.request("GET", f"/api/media/{media_id}", headers={"Range": "bytes=99999999-"})
        self.assertEqual(status, 416)

        # labels / notes / title patch
        status, data, _ = self.request("PATCH", f"/api/entries/{entry_id}", {
            "title": "Morning brief roundtrip", "tags": ["demo", "english", "demo"], "reaction": "🔥", "notes": "Verified by tests.",
        })
        self.assertEqual(status, 200, data)
        entry = data["entry"]
        self.assertEqual(entry["title"], "Morning brief roundtrip")
        self.assertEqual(entry["tags"], ["demo", "english"])
        self.assertEqual(entry["reaction"], "🔥")
        self.assertEqual(entry["notes"], "Verified by tests.")

        for qs in ("q=roundtrip", "tag=demo", "reaction=%F0%9F%94%A5", "language=en"):
            status, data, _ = self.request("GET", f"/api/entries?{qs}")
            self.assertEqual(status, 200)
            self.assertIn(entry_id, [e["id"] for e in data["items"]], qs)
            self.assertNotIn("words", data["items"][0])
        status, data, _ = self.request("GET", "/api/entries?q=zzzz-no-such-text")
        self.assertEqual(data["total"], 0)

        # delete entry removes media too
        status, data, _ = self.request("DELETE", f"/api/entries/{entry_id}")
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", f"/api/entries/{entry_id}")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", f"/api/media/{media_id}")
        self.assertEqual(status, 404)

    def test_03_hindi_auto_manual_variant_and_unsaved_job(self):
        job = self.wait_job(self.upload_job("hi-sample.wav", HI_SAMPLE.read_bytes(), {"language": "auto"})["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["detected"]["lang"], "hi")
        self.assertGreater(job["detected"]["p"], 0.5)
        self.assertEqual(job["resolved_language"], "hi")
        self.assertIn("नमस्ते", job["result"]["text"])
        self.assertEqual(job["result"]["language"], "hi")
        self.assertTrue(job["entry_id"])

        # manual Devanagari variant, greedy beam, no autosave
        job2 = self.wait_job(self.upload_job("hi-sample.wav", HI_SAMPLE.read_bytes(),
                                             {"language": "hi-Deva", "beam": 1, "autosave": False})["id"])
        self.assertEqual(job2["status"], "done", job2.get("error"))
        self.assertIsNone(job2["entry_id"])
        self.assertEqual(job2["result"]["language"], "hi-Deva")
        self.assertEqual(job2["result"]["beam"], 1)
        self.assertIn("नमस्ते", job2["result"]["text"])
        media_id = job2["media"]["media_id"]

        # save unsaved job to library
        status, data, _ = self.request("POST", "/api/entries", {"job_id": job2["id"]})
        self.assertEqual(status, 200, data)
        entry = data["entry"]
        self.assertEqual(entry["language"], "hi-Deva")
        self.assertEqual(entry["media_id"], media_id)
        # deleting the finished job keeps media because an entry references it
        status, data, _ = self.request("DELETE", f"/api/jobs/{job2['id']}")
        self.assertEqual(status, 200, data)
        status, _, _ = self.request("GET", f"/api/media/{media_id}")
        self.assertEqual(status, 200)
        self.request("DELETE", f"/api/entries/{entry['id']}")

    def test_04_context_biasing_and_greedy_beam(self):
        job = self.wait_job(self.upload_job("en-sample.wav", EN_SAMPLE.read_bytes(), {
            "language": "en", "beam": 1, "paragraph": True, "autosave": False,
            "context": {"title": "Bunty Raghani TinyASR", "caption": "Weekly demo", "description": "", "score": 2.0},
        })["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        # Greedy beam (1) does not run the context-biasing graph inside tinyasr's decoder.
        self.assertFalse(job["stats"]["context_used"])
        self.assertEqual(job["stats"]["beam"], 1)
        self.assertEqual(job["result"]["beam"], 1)
        self.assertIn("Tiny ASR", job["result"]["text"])
        media_id = job["media"]["media_id"]
        # discard unsaved job -> media cleaned up
        status, data, _ = self.request("DELETE", f"/api/jobs/{job['id']}")
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", f"/api/media/{media_id}")
        self.assertEqual(status, 404)

        # With beam >= 2 the bias is applied; the stats chip should say so.
        job4 = self.wait_job(self.upload_job("en-sample.wav", EN_SAMPLE.read_bytes(), {
            "language": "en", "beam": 4, "autosave": False,
            "context": {"title": "Bunty Raghani TinyASR", "caption": "Weekly demo", "description": "", "score": 2.0},
        })["id"])
        self.assertEqual(job4["status"], "done", job4.get("error"))
        self.assertTrue(job4["stats"]["context_used"])
        # Biasing toward "TinyASR" can legitimately change the spacing of the spoken "Tiny A S R".
        self.assertIn("tinyasr", job4["result"]["text"].replace(" ", "").lower())
        status, _, _ = self.request("DELETE", f"/api/jobs/{job4['id']}")
        self.assertEqual(status, 200)

    def test_05_validation_and_cancel(self):
        # unsupported upload extension
        status, data, _ = self.request("POST", "/api/jobs", {"source": {"type": "upload", "filename": "notes.xyz"}, "options": {}})
        self.assertEqual(status, 400, data)
        # bad or missing links
        for url in ("", "file:///etc/passwd", "ftp://example.com/a.mp3", "not a url"):
            status, data, _ = self.request("POST", "/api/jobs", {"source": {"type": "url", "url": url}, "options": {}})
            self.assertEqual(status, 400, (url, data))
        # invalid language
        status, data, _ = self.request("POST", "/api/jobs", {"source": {"type": "url", "url": "https://example.com/a.mp3"},
                                                             "options": {"language": "xx"}})
        self.assertEqual(status, 400, data)
        # cancel a job while it is awaiting its upload
        status, data, _ = self.request("POST", "/api/jobs", {"source": {"type": "upload", "filename": "x.wav"}, "options": {}})
        self.assertEqual(status, 200, data)
        job_id, upload_url = data["job"]["id"], data["upload_url"]
        status, data, _ = self.request("DELETE", f"/api/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertEqual(data["job"]["status"], "cancelled")
        status, data, _ = self.request("PUT", upload_url, raw=b"1234", headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 400, data)
        # missing resources
        self.assertEqual(self.request("GET", "/api/jobs/deadbeef")[0], 404)
        self.assertEqual(self.request("GET", "/api/entries/nope")[0], 404)
        self.assertEqual(self.request("PATCH", "/api/entries/nope", {"title": "x"})[0], 404)
        self.assertEqual(self.request("POST", "/api/entries", {})[0], 400)
        self.assertEqual(self.request("PATCH", "/api/entries/nope", {})[0], 400)
        self.assertEqual(self.request("DELETE", "/api/entries/nope")[0], 404)
        # missing static assets are real 404s; only extension-less app routes fall back to index.html
        self.assertEqual(self.request("GET", "/telegram-media-downloader.meta.js")[0], 404)
        self.assertEqual(self.request("GET", "/missing-asset.css")[0], 404)
        self.assertEqual(self.request("GET", "/library")[0], 200)
        self.assertEqual(self.request("GET", "/api/nope")[0], 404)

    def test_06_direct_mp3_and_mp4_links(self):
        mp3_url = f"http://127.0.0.1:{self.static_port}/clip.mp3"
        job = self.url_job(mp3_url, {"language": "auto", "autosave": False})
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertFalse(job["media"]["is_video"])
        self.assertEqual(job["media"]["mime"], "audio/mpeg")
        self.assertIn("Tiny ASR", job["result"]["text"])
        self.assertEqual(job["source"]["type"], "url")
        self.request("DELETE", f"/api/jobs/{job['id']}")

        mp4_url = f"http://127.0.0.1:{self.static_port}/clip.mp4"
        job = self.url_job(mp4_url, {"language": "auto", "autosave": False})
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertTrue(job["media"]["is_video"])
        self.assertEqual(job["media"]["mime"], "video/mp4")
        self.assertIn("Tiny ASR", job["result"]["text"])
        status, _, headers = self.request("GET", f"/api/media/{job['media']['media_id']}", headers={"Range": "bytes=0-9"})
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("Content-Type"), "video/mp4")
        self.request("DELETE", f"/api/jobs/{job['id']}")

    def test_08_cancel_running_job_cleans_up(self):
        long_bytes = (self.static_dir / "long.wav").read_bytes()
        status, data, _ = self.request("POST", "/api/jobs", {
            "source": {"type": "upload", "filename": "long-cancel.wav"},
            "options": {"language": "en", "beam": 4, "autosave": True},
        })
        self.assertEqual(status, 200, data)
        job_id = data["job"]["id"]
        status, data, _ = self.request("PUT", data["upload_url"], raw=long_bytes,
                                       headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200, data)
        # wait until the worker is actually transcribing, then cancel
        deadline = time.time() + 20
        while time.time() < deadline:
            job = self.request("GET", f"/api/jobs/{job_id}")[1]["job"]
            if job["status"] == "processing" and job["stage"] == "transcribing":
                break
            if job["status"] in ("done", "error"):
                self.skipTest("transcription finished before it could be cancelled")
            time.sleep(0.05)
        status, data, _ = self.request("DELETE", f"/api/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertTrue(data.get("cancelled"))
        deadline = time.time() + 15
        while time.time() < deadline:
            job = self.request("GET", f"/api/jobs/{job_id}")[1]["job"]
            if job["status"] == "cancelled":
                break
            time.sleep(0.1)
        self.assertEqual(job["status"], "cancelled")
        self.assertIsNone(job["entry_id"])
        media_id = job["media"]["media_id"]
        status, _, _ = self.request("GET", f"/api/media/{media_id}")
        self.assertEqual(status, 404, "cancelled job media should be removed")
        status, data, _ = self.request("GET", "/api/entries?q=long-cancel")
        self.assertEqual(data["total"], 0)

    @unittest.skipUnless(os.environ.get("TINYASR_TEST_YOUTUBE") == "1", "set TINYASR_TEST_YOUTUBE=1 to test live YouTube download")
    def test_07_youtube_link(self):
        job = self.url_job("https://www.youtube.com/watch?v=jNQXAC9IVRw", {"language": "auto", "autosave": False})
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["detected"]["lang"], "en")
        self.assertIn("elephants", job["result"]["text"].lower())
        self.assertTrue(job["title"])
        self.request("DELETE", f"/api/jobs/{job['id']}")


if __name__ == "__main__":
    unittest.main()
