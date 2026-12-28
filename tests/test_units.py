"""Small pure-Python unit tests (no models or server needed)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.tinyasr_engine import build_segments  # noqa: E402


def w(text, start, end, join=False):
    d = {"text": text, "start": start, "end": end}
    if join:
        d["join"] = True
    return d


class BuildSegmentsTests(unittest.TestCase):
    def test_joins_words_with_spaces_except_join_flag(self):
        words = [w("Hello", 0.0, 0.4), w(",", 0.4, 0.45, join=True), w("world", 0.5, 0.9), w("!", 0.9, 0.95, join=True)]
        segs, text = build_segments(words)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "Hello, world!")
        self.assertEqual(text, "Hello, world!")
        self.assertEqual(segs[0]["start"], 0.0)
        self.assertEqual(segs[0]["end"], 0.95)
        self.assertTrue(segs[0]["para_start"])

    def test_paragraph_and_line_tokens(self):
        words = [
            w("First", 0.0, 0.5), w("sentence.", 0.5, 1.2),
            w("\n", 1.2, 1.2, join=True),
            w("Second", 1.5, 2.0), w("line.", 2.0, 2.4),
            w("\n\n", 2.4, 2.4, join=True),
            w("New", 3.0, 3.3), w("paragraph.", 3.3, 3.9),
        ]
        segs, text = build_segments(words)
        self.assertEqual([s["text"] for s in segs], ["First sentence.", "Second line.", "New paragraph."])
        self.assertEqual([s["para_start"] for s in segs], [True, False, True])
        self.assertEqual(text, "First sentence.\nSecond line.\n\nNew paragraph.")
        # newline tokens are never exposed as clickable words
        for s in segs:
            for word in s["words"]:
                self.assertNotIn(word["text"], ("\n", "\n\n"))

    def test_gap_splits_long_pauses(self):
        words = [w("One", 0.0, 0.4), w("two", 0.4, 0.9), w("three", 0.95, 1.4), w("four", 1.4, 1.7),
                 w("Five", 3.4, 3.8), w("six", 3.8, 4.2)]
        segs, text = build_segments(words)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["text"], "One two three four")
        self.assertEqual(segs[1]["text"], "Five six")
        self.assertFalse(segs[1]["para_start"])
        self.assertEqual(text, "One two three four\nFive six")
        # a very short fragment followed by a silence keeps one segment unless the silence is long
        short = [w("Mm", 0.0, 0.4), w("hmm", 0.4, 0.9), w("Okay", 2.6, 3.0)]
        self.assertEqual(len(build_segments(short)[0]), 1)

    def test_empty_input(self):
        segs, text = build_segments([])
        self.assertEqual(segs, [])
        self.assertEqual(text, "")

    def test_devanagari_and_rtl_text_preserved(self):
        words = [w("नमस्ते", 0.0, 0.6), w("दोस्तों,", 0.6, 1.2), w("यह", 1.25, 1.4), w("डेमो", 1.4, 1.9), w("है.", 1.9, 2.1)]
        segs, text = build_segments(words)
        self.assertEqual(segs[0]["text"], "नमस्ते दोस्तों, यह डेमो है.")
        self.assertEqual(text, "नमस्ते दोस्तों, यह डेमो है.")


if __name__ == "__main__":
    unittest.main()
