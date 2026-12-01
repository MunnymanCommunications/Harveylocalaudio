"""NexusMemory with Lantern Nexus unreachable: facts go to the local JSON fallback, forgets are queued.
Run:  python -m unittest backend/tests/test_nexus_memory_fallback.py"""
import json
import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from nexus_memory import NexusMemory  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port  # nothing listens here


class NexusFallbackTest(unittest.TestCase):
    def test_offline_save_recall_forget(self):
        d = tempfile.mkdtemp(prefix="harvey-nexus-test-")
        m = NexusMemory(f"http://127.0.0.1:{_free_port()}", os.path.join(d, "memory.json"), timeout=1)
        self.assertIn("Lantern Nexus is offline", m.remember("gate code", "4411"))
        self.assertEqual(json.load(open(os.path.join(d, "memory.json")))["gate code"]["value"], "4411")
        self.assertIn("gate code: 4411", m.get_memory_context("what is the gate code"))
        self.assertEqual(m.search("gate")[0]["fact"], "4411")
        self.assertIn("will be removed there", m.forget("gate code"))
        self.assertEqual(json.load(open(os.path.join(d, "memory.json"))), {})
        self.assertEqual(json.load(open(os.path.join(d, "nexus_pending_deletes.json"))), ["gate code"])


if __name__ == "__main__":
    unittest.main()
