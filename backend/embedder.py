"""Meaning-based lookup helper: text -> vector through the local Ollama (nomic-embed-text on the Lantern drives).
Synchronous on purpose (SurvivalRAG.search is synchronous); each call is a short local request with a hard timeout.
Nothing leaves the computer: the opener ignores proxies and Ollama is on 127.0.0.1."""
import json
import logging
import urllib.request
from typing import List

logger = logging.getLogger(__name__)
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str, timeout: float = 4.0, keep_alive: str = "30m"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.keep_alive = keep_alive

    def __call__(self, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for i in range(0, len(texts), 16):
            body = json.dumps({"model": self.model, "input": texts[i:i + 16], "keep_alive": self.keep_alive}).encode()
            req = urllib.request.Request(f"{self.base_url}/api/embed", body, {"Content-Type": "application/json"})
            with _opener.open(req, timeout=self.timeout) as r:
                out += json.load(r)["embeddings"]
        if len(out) != len(texts):
            raise RuntimeError("embedding service returned the wrong number of vectors")
        return out
