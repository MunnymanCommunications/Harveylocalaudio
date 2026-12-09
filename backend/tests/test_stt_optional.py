"""A speech engine that cannot load must not stop Harvey from opening (it did on Windows)."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio_pipeline  # noqa: E402


class BrokenSpeechEngine(unittest.TestCase):
    def test_start_continues_to_the_language_model(self):
        pipe = audio_pipeline.AudioPipeline.__new__(audio_pipeline.AudioPipeline)
        pipe.config = {"stt": {}, "llm": {}}
        reached = []

        def llm(_config):
            reached.append(True)
            raise KeyboardInterrupt        # far enough: stop here without building the rest
        with mock.patch.object(audio_pipeline, "create_stt", side_effect=ModuleNotFoundError("pkg_resources")), \
                mock.patch.object(audio_pipeline, "OllamaClient", llm):
            with self.assertRaises(KeyboardInterrupt):
                asyncio.run(pipe.initialize())
        self.assertTrue(reached)


if __name__ == "__main__":
    unittest.main()
