"""An older Ollama (v0.12) answers HTTP 400 "does not support thinking" for ANY `think` setting when the model cannot
think (a plain instruct model such as qwen3:4b-instruct). Harvey must step down: think -> think off -> no setting,
and remember it. A newer Ollama accepts think:false and must keep receiving it.
Run:  backend/venv/bin/python -m unittest backend/tests/test_llm_think.py"""
import asyncio
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from llm_client import OllamaClient  # noqa: E402


def server(reject_any_think: bool):
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            if reject_any_think and "think" in body:
                data = json.dumps({"error": "registry.ollama.ai/library/qwen3:4b-instruct does not support thinking"}).encode()
                self.send_response(400)
            else:
                data = (json.dumps({"message": {"role": "assistant", "content": "Press hard on the wound."}, "done": False}) + "\n"
                        + json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}) + "\n").encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


async def reply(client) -> str:
    out = ""
    async for kind, val in client.chat_stream_with_tools([{"role": "user", "content": "help"}], []):
        if kind == "text":
            out += val
    return out


class ThinkSettingTests(unittest.TestCase):
    def client(self, srv, think=False):
        return OllamaClient({"model": "qwen3:4b-instruct", "base_url": f"http://127.0.0.1:{srv.server_port}", "think": think})

    def test_old_ollama_that_rejects_think_false_still_answers_and_remembers(self):
        srv, seen = server(reject_any_think=True)
        try:
            c = self.client(srv, think=False)
            self.assertEqual(asyncio.run(reply(c)), "Press hard on the wound.")
            self.assertEqual(["think" in b for b in seen], [True, False])      # tried with, then without
            seen.clear()
            self.assertEqual(asyncio.run(reply(c)), "Press hard on the wound.")
            self.assertEqual(["think" in b for b in seen], [False])            # remembered: no wasted first try
        finally:
            srv.shutdown()

    def test_thinking_on_steps_down_twice(self):
        srv, seen = server(reject_any_think=True)
        try:
            c = self.client(srv, think=True)
            self.assertEqual(asyncio.run(reply(c)), "Press hard on the wound.")
            self.assertEqual([b.get("think", "absent") for b in seen], [True, False, "absent"])
        finally:
            srv.shutdown()

    def test_newer_ollama_keeps_getting_think_false(self):
        srv, seen = server(reject_any_think=False)
        try:
            c = self.client(srv, think=False)
            self.assertEqual(asyncio.run(reply(c)), "Press hard on the wound.")
            self.assertEqual([b.get("think", "absent") for b in seen], [False])
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
