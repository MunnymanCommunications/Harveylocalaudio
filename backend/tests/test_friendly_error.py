"""A reply that times out must say so in plain words (it used to show only a library message in a tiny status line)."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402


class SocketTimeoutError(Exception):       # aiohttp's own class has this name
    pass


class FriendlyError(unittest.TestCase):
    def test_timeouts_are_explained(self):
        for e in (asyncio.TimeoutError(), SocketTimeoutError("Timeout on reading data from socket")):
            msg = main.friendly_error(e)
            self.assertIn("took too long", msg)
            self.assertNotIn("socket", msg.lower())

    def test_other_errors_keep_their_reason(self):
        self.assertEqual(main.friendly_error(RuntimeError("Ollama chat failed (500)")), "Harvey could not answer: Ollama chat failed (500)")


if __name__ == "__main__":
    unittest.main()
