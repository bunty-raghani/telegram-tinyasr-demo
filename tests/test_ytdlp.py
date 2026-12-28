"""Regression tests for the yt-dlp output pump (fake yt-dlp binary, no network).

The original bug: the `lines` list was assigned inside pump() without `nonlocal`,
so the reader thread died with UnboundLocalError on the first output line. Progress
never reached the UI and real yt-dlp error messages were lost.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import audio_utils  # noqa: E402
from server.audio_utils import AudioError  # noqa: E402

FAKE_OK = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
out = args[args.index("-o") + 1]
path = pathlib.Path(out.replace("%(ext)s", "mp4"))
path.parent.mkdir(parents=True, exist_ok=True)
path.write_bytes(b"\x00" * 8192)
(path.parent / "source.info.json").write_text(json.dumps({
    "title": "Fake Clip", "duration": 12.5, "uploader": "Tester",
    "thumbnail": "https://example.com/t.jpg", "extractor_key": "Youtube",
}))
print("[download]   0.0% of 1.00MiB at Unknown", flush=True)
print("[download]  50.0% of 1.00MiB at 1.00MiB/s ETA 00:01", flush=True)
print("[download] 100% of 1.00MiB in 00:01", flush=True)
print(str(path), flush=True)
'''

FAKE_FAIL = r'''#!/usr/bin/env python3
import sys
print("[youtube] Extracting URL", flush=True)
print("ERROR: Video unavailable", flush=True)
sys.exit(1)
'''

FAKE_SLOW = r'''#!/usr/bin/env python3
import time
print("[download]   1.0% of 99.00MiB at 1.00MiB/s ETA 05:00", flush=True)
time.sleep(30)
'''


class YtDlpPumpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tinyasr-fake-ytdlp-"))
        self.out = self.tmp / "job"
        self.out.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake(self, body: str) -> Path:
        path = self.tmp / "yt-dlp"
        path.write_text(body)
        path.chmod(0o755)
        return path

    def test_progress_info_and_filepath_are_read(self):
        fake = self._fake(FAKE_OK)
        progress: list[float] = []
        with mock.patch.dict(os.environ, {"YTDLP_BIN": str(fake)}):
            res = audio_utils._ytdlp_download("https://example.com/watch?v=x", self.out, on_progress=progress.append)
        self.assertTrue(Path(res["path"]).exists())
        self.assertEqual(res["title"], "Fake Clip")
        self.assertEqual(res["duration"], 12.5)
        self.assertEqual(res["uploader"], "Tester")
        self.assertEqual(res["extractor"], "Youtube")
        self.assertEqual(res["thumbnail"], "https://example.com/t.jpg")
        # Pump parsed the percentage lines instead of dying on the first one.
        self.assertEqual(progress, [0.0, 0.5, 0.99, 1.0])

    def test_real_yt_dlp_error_is_surfaced(self):
        fake = self._fake(FAKE_FAIL)
        with mock.patch.dict(os.environ, {"YTDLP_BIN": str(fake)}):
            with self.assertRaises(AudioError) as ctx:
                audio_utils._ytdlp_download("https://example.com/watch?v=x", self.out)
        self.assertIn("Video unavailable", str(ctx.exception))
        self.assertNotIn("exited with status", str(ctx.exception))

    def test_cancel_stops_download_and_reader_thread(self):
        import threading
        import time
        fake = self._fake(FAKE_SLOW)
        cancel = threading.Event()
        started = time.time()

        def on_progress(p: float):
            cancel.set()

        with mock.patch.dict(os.environ, {"YTDLP_BIN": str(fake)}):
            with self.assertRaises(audio_utils.DownloadCancelled):
                audio_utils._ytdlp_download("https://example.com/watch?v=slow", self.out,
                                            on_progress=on_progress, cancel_event=cancel)
        # The fake sleeps for 30 s; cancelling should return within a couple of seconds.
        self.assertLess(time.time() - started, 6.0)


if __name__ == "__main__":
    unittest.main()
