"""
MemoryManager must not lose facts written by someone else (Harvey Voice writes the same
harvey_memory.json). Uses temp files only.  Run:  python -m unittest backend/tests/test_memory_manager.py
"""
import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from memory_manager import MemoryManager  # noqa: E402


def _writer(path, prefix, n):
    m = MemoryManager(path)
    for i in range(n):
        m.remember(f"{prefix} {i}", f"value {i}")


class MemoryManagerSharingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="harvey-mem-test-")
        self.path = os.path.join(self.dir, "harvey_memory.json")

    def test_two_instances_keep_each_others_facts(self):
        a, b = MemoryManager(self.path), MemoryManager(self.path)
        a.remember("dog name", "Rex")
        b.remember("truck colour", "red")          # b was created before a's write
        a.remember("wifi password hint", "the usual")
        self.assertEqual(set(MemoryManager(self.path).list_all()),
                         {"dog name", "truck colour", "wifi password hint"})
        self.assertIn("truck colour: red", a.get_memory_context())
        self.assertIn("dog name: Rex", b.get_memory_context())
        b.forget("dog name")
        self.assertEqual(set(a.list_all()), {"truck colour", "wifi password hint"})

    def test_external_write_like_harvey_voice(self):
        m = MemoryManager(self.path)
        m.remember("io fact", "from iO")
        # Harvey Voice (thinker.py Memory._write): load, change, tmp file + os.replace
        with open(self.path) as f:
            data = json.load(f)
        data["voice fact"] = {"value": "from Voice", "saved_at": "2026-01-01T00:00:00",
                              "updated_at": "2026-01-01T00:00:00"}
        with open(self.path + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(self.path + ".tmp", self.path)
        self.assertIn("voice fact: from Voice", m.get_memory_context())   # seen without restart
        self.assertEqual(m.recall("voice fact"), "from Voice")
        self.assertEqual(m.get_entry_count(), 2)
        m.remember("another io fact", "x")                                  # must not drop Voice's fact
        m.forget("io fact")
        with open(self.path) as f:
            on_disk = json.load(f)
        self.assertEqual(set(on_disk), {"voice fact", "another io fact"})

    def test_update_keeps_saved_at(self):
        m = MemoryManager(self.path)
        m.remember("car", "blue")
        first = json.load(open(self.path))["car"]
        time.sleep(0.01)
        self.assertTrue(m.remember("car", "green").startswith("Updated"))
        second = json.load(open(self.path))["car"]
        self.assertEqual(second["value"], "green")
        self.assertEqual(second["saved_at"], first["saved_at"])
        self.assertNotEqual(second["updated_at"], first["updated_at"])

    def test_empty_topic_never_forgets_everything(self):
        m = MemoryManager(self.path)
        m.remember("a", "1")
        self.assertTrue(m.forget("").startswith("Error"))
        self.assertEqual(m.list_all(), ["a"])

    def test_concurrent_processes_lose_nothing(self):
        MemoryManager(self.path)
        procs = [multiprocessing.Process(target=_writer, args=(self.path, f"p{k}", 25)) for k in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        self.assertEqual(MemoryManager(self.path).get_entry_count(), 100)


if __name__ == "__main__":
    unittest.main()
