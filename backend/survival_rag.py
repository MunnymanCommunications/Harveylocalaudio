"""
SurvivalRAG - Retrieval Augmented Generation for Survival Knowledge
Reduces hallucinations by grounding AI responses in real survival manuals
"""

import logging
import json
import math
import os
import re
from collections import Counter
from pathlib import Path
from typing import List, Dict, Any, Optional
import pickle

logger = logging.getLogger(__name__)


_STOP = frozenset("""a about above after again all also am an and any are as at be because been before being below between both but by
can could did do does doing down during each few for from further get got had has have having he her here hers him his how i if in
into is it its just me more most my no nor not now of off on once only or other our out over own same she should so some such than
that the their them then there these they this those through to too under until up very was we were what when where which while who
whom why will with would you your yours im ive dont cant wont thats youre theyre please help need want really""".split())


def _stem(w: str) -> str:
    for suf in ("ing", "ies", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _tokens(text: str):
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP and len(w) > 1]


class SurvivalRAG:
    """
    Survival Knowledge Retrieval System

    Features:
    - 70+ survival and first-aid manuals
    - Fast local search (no internet needed)
    - Reduces AI hallucinations
    - Ultra-low latency mode
    - Works over mesh networks (Meshtastic compatible)
    """

    # Choosing the card: the best word match, confirmed by meaning when an embedding model is available. A wrong card is worse than
    # no card (a small model follows it), so both paths prefer to say nothing. Tuned on the 124-question eval and checked on a
    # separate 68-question set that was not tuned on (~/ark/ember-eval/eval120/retr_grid.py): on the fresh set the hybrid finds
    # the right card for about 44 of 60 with 3 wrong and nothing injected where no card fits; keywords alone find 36 with 7 wrong.
    NOTES_INSTRUCTIONS = (
        "The notes above may or may not fit the question. If they fit, answer from them: give the most important action first, in plain words, "
        "then the next steps in order, and use the exact numbers, doses and warnings in the notes; do not invent or change them. "
        "If they do not fit the question, ignore them and answer from what you know. "
        "Never begin with 'call emergency services' or 'seek medical help'; begin with the first thing the person can do right now."
    )
    KEYWORD_MIN_SCORE = 10.0
    PHRASE_BONUS = 8.0
    KEYWORD_WEAK_MIN = 6.0       # ...or at least this, when it is at least KEYWORD_WEAK_RATIO times the second-best card
    KEYWORD_WEAK_RATIO = 1.3
    HYBRID_MIN = 0.78            # cosine + 0.01 * keyword score (capped at 20)
    HYBRID_MARGIN = 0.02         # the best card must beat the second by this much, else the question is ambiguous: no card
    KEYWORD_WEIGHT = 0.01
    DOC_PREFIX = "search_document: "      # nomic-embed-text wants these prefixes
    QUERY_PREFIX = "search_query: "

    def __init__(self, manuals_dir: str = "survival_manuals"):
        self.manuals_dir = Path(manuals_dir)
        self.index = None
        self.documents = []
        self.manual_metadata = {}
        self.embedder = None          # callable: list of texts -> list of vectors (see embedder.py)
        self._card_vectors = None
        self._card_vectors_for = None
        self._query_cache = {}
        self._embed_failed = False
        self.cache_path = None

    # ---- meaning-based matching (optional)
    def set_embedder(self, embedder, cache_path=None):
        self.embedder = embedder
        self.cache_path = cache_path
        self._card_vectors = None
        self._embed_failed = False

    def _card_text(self, doc) -> str:
        return f"{self.DOC_PREFIX}{doc.get('title', '')}. {doc.get('keywords', '')}. {doc.get('content', '')[:350]}"

    @staticmethod
    def _unit(v):
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def warm(self) -> bool:
        """Embed every card once (a couple of seconds). Cached on disk when cache_path is set. Call from a worker thread."""
        if not self.embedder or not self.documents:
            return False
        import hashlib
        # every card is embedded once as a whole and once per example question ("queries"); a question matches the best of them
        texts, owner = [], []
        for j, d in enumerate(self.documents):
            for t in [self._card_text(d)] + [self.QUERY_PREFIX + q for q in d.get("queries", [])]:
                texts.append(t); owner.append(j)
        self._owner = owner
        self._texts = texts
        key = hashlib.sha256(("\n".join(texts) + "|" + str(getattr(self.embedder, "model", ""))).encode()).hexdigest()
        if self._card_vectors is not None and self._card_vectors_for == key:
            return True
        try:
            if self.cache_path and os.path.exists(self.cache_path):
                cached = json.load(open(self.cache_path))
                if cached.get("key") == key:
                    self._card_vectors, self._card_vectors_for = cached["vectors"], key
                    return True
            vecs = [self._unit(v) for v in self.embedder(texts)]
            self._card_vectors, self._card_vectors_for = vecs, key
            if self.cache_path:
                try:
                    os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
                    json.dump({"key": key, "vectors": vecs}, open(self.cache_path, "w"))
                except OSError:
                    pass
            return True
        except Exception as e:  # noqa: BLE001  (the service is down or has no embedding model: keyword matching still works)
            logger.warning(f"Card embeddings unavailable ({e}); using keyword matching only")
            self._embed_failed = True
            return False

    def _query_vector(self, query: str):
        if query in self._query_cache:
            return self._query_cache[query]
        vec = self._unit(self.embedder([self.QUERY_PREFIX + query])[0])
        if len(self._query_cache) > 200:
            self._query_cache.clear()
        self._query_cache[query] = vec
        return vec

    async def initialize(self):
        """Load survival manuals and build search index"""
        logger.info("Initializing SurvivalRAG system...")

        try:
            # Load pre-built index if available
            index_path = self.manuals_dir / "survival_index.pkl"
            if index_path.exists():
                logger.info("Loading pre-built survival knowledge index...")
                with open(index_path, 'rb') as f:
                    data = pickle.load(f)
                    self.documents = data['documents']
                    self.manual_metadata = data['metadata']
                    self.index = data.get('index')
                logger.info(f"Loaded {len(self.documents)} survival knowledge chunks")
            else:
                logger.info("Building survival knowledge index from manuals...")
                await self._build_index_from_manuals()

        except Exception as e:
            logger.warning(f"Could not load SurvivalRAG index: {e}")
            logger.warning("Running without survival knowledge augmentation")

    async def _build_index_from_manuals(self):
        """Build search index from survival manual files"""
        if not self.manuals_dir.exists():
            logger.warning(f"Manuals directory not found: {self.manuals_dir}")
            return

        # Load all manual chunks
        manual_files = list(self.manuals_dir.glob("*.json"))

        for manual_file in manual_files:
            try:
                with open(manual_file, 'r') as f:
                    manual_data = json.load(f)

                manual_name = manual_data.get('name', manual_file.stem)
                chunks = manual_data.get('chunks', [])

                self.manual_metadata[manual_name] = {
                    'file': str(manual_file),
                    'description': manual_data.get('description', ''),
                    'categories': manual_data.get('categories', []),
                    'chunk_count': len(chunks)
                }

                self.documents.extend(chunks)

                logger.info(f"Loaded {len(chunks)} chunks from {manual_name}")

            except Exception as e:
                logger.error(f"Error loading manual {manual_file}: {e}")

        logger.info(f"Total survival knowledge chunks: {len(self.documents)}")

        # Save index (not in the Lantern edition: its app folder is read-only by design and the JSON loads instantly)
        if not os.environ.get('LANTERN_HOME') and not os.environ.get('LANTERN_DATA'):
            self._save_index()

    def _save_index(self):
        """Save built index for faster loading"""
        index_path = self.manuals_dir / "survival_index.pkl"
        try:
            with open(index_path, 'wb') as f:
                pickle.dump({
                    'documents': self.documents,
                    'metadata': self.manual_metadata,
                    'index': self.index
                }, f)
            logger.info(f"Saved survival knowledge index to {index_path}")
        except Exception as e:
            logger.error(f"Could not save index: {e}")

    def _prepare(self):
        """Per-card weighted word counts and document frequencies (cheap: a few dozen to a few thousand cards)."""
        if getattr(self, "_prepared_for", None) == len(self.documents):
            return
        self._weighted = []
        df = Counter()
        for doc in self.documents:
            w = Counter()
            for tok in _tokens(doc.get("title", "")):
                w[tok] += 3.0
            for tok in _tokens(doc.get("keywords", "")):
                w[tok] += 4.0
            for tok in _tokens(doc.get("content", "")):
                w[tok] += 1.0
            self._weighted.append(w)
            df.update(w.keys())
        n = max(1, len(self.documents))
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self._prepared_for = len(self.documents)

    def _keyword_scores(self, query: str):
        self._prepare()
        q = [t for t in _tokens(query)]
        qtext = " " + re.sub(r"[^a-z0-9 ]+", "", query.lower().replace("'", "")) + " "
        out = []
        for doc, w in zip(self.documents, self._weighted):
            score = 0.0
            for tok in set(q):
                tf = w.get(tok, 0.0)
                if tf:
                    score += self._idf.get(tok, 1.0) * (tf / (tf + 2.0)) * 3.0
            # an explicit phrase from the card ("baby not breathing") is worth more than loose words
            phrases = doc.get("phrases") or []
            if phrases and any(ph in qtext for ph in phrases):
                score += self.PHRASE_BONUS
            out.append(score)
        return out

    def _as_result(self, doc, score):
        return {'content': doc.get('content', ''), 'title': doc.get('title', ''), 'manual': doc.get('manual', 'Unknown'),
                'page': doc.get('page'), 'score': round(score, 2)}

    def rank(self, query: str, k: int = 8) -> List[Dict[str, Any]]:
        """The k best-looking cards for a question WITHOUT any threshold, best first (hybrid when embeddings are ready, else keywords).
        Used to give a language model a short list to choose from."""
        if not self.documents or not any(_tokens(query)):
            return []
        kw = self._keyword_scores(query)
        if self.embedder and not self._embed_failed:
            if self._card_vectors is None:
                self.warm()
            if self._card_vectors is not None and len(self._card_vectors) == len(getattr(self, "_owner", [])):
                try:
                    qv = self._query_vector(query)
                    best = [-1.0] * len(self.documents)
                    for owner, dv in zip(self._owner, self._card_vectors):
                        cos = sum(a * b for a, b in zip(qv, dv))
                        if cos > best[owner]:
                            best[owner] = cos
                    rows = sorted(((best[j] + self.KEYWORD_WEIGHT * min(kw[j], 20.0), j) for j in range(len(self.documents))), reverse=True)
                    return [self._as_result(self.documents[j], sc) | {'index': j} for sc, j in rows[:k]]
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Embedding lookup failed ({e}); using keyword matching only")
                    self._embed_failed = True
        order = sorted(range(len(kw)), key=lambda j: -kw[j])[:k]
        return [self._as_result(self.documents[j], kw[j]) | {'index': j} for j in order]

    def search(self, query: str, top_k: int = 3, min_score: Optional[float] = None) -> List[Dict[str, Any]]:
        """
        Find the cards that best match a question. Words are lower-cased, filler words are dropped, word endings are
        trimmed (bleeding, bleeds -> bleed), and title / keyword matches count for more than body matches. When an
        embedding model is available the choice is confirmed by meaning (hybrid score). Returns [] when nothing matches
        well enough or two cards fit equally well, so unrelated or unclear chat is never given the wrong reference card.
        `min_score` forces the keyword-only rule with that threshold (used by tests and tools).
        """
        if not self.documents:
            return []
        kw = self._keyword_scores(query)
        if not any(_tokens(query)):
            return []
        if min_score is None and self.embedder and not self._embed_failed:
            if self._card_vectors is None:
                self.warm()                      # normally already done in the background at start-up
            if self._card_vectors is not None and len(self._card_vectors) == len(getattr(self, "_owner", [])):
                try:
                    qv = self._query_vector(query)
                    best = [-1.0] * len(self.documents)
                    for owner, dv in zip(self._owner, self._card_vectors):
                        cos = sum(a * b for a, b in zip(qv, dv))
                        if cos > best[owner]:
                            best[owner] = cos
                    rows = sorted(((best[j] + self.KEYWORD_WEIGHT * min(kw[j], 20.0), j) for j in range(len(self.documents))), reverse=True)
                    if rows[0][0] < self.HYBRID_MIN:
                        return []
                    if len(rows) > 1 and rows[0][0] - rows[1][0] < self.HYBRID_MARGIN:
                        return []
                    picked = [r for r in rows[:top_k] if r[0] >= self.HYBRID_MIN]
                    return [self._as_result(self.documents[j], sc) for sc, j in picked]
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Embedding lookup failed ({e}); using keyword matching only")
                    self._embed_failed = True
        if min_score is not None:
            scored = [self._as_result(d, s) for d, s in zip(self.documents, kw) if s >= min_score]
            scored.sort(key=lambda x: x['score'], reverse=True)
            return scored[:top_k]
        order = sorted(range(len(kw)), key=lambda j: -kw[j])
        top = kw[order[0]]
        second = kw[order[1]] if len(order) > 1 else 0.0
        # a strong match, or a weaker one that clearly beats every other card (short emergencies like "my baby is not breathing")
        if not (top >= self.KEYWORD_MIN_SCORE or (top >= self.KEYWORD_WEAK_MIN and top >= self.KEYWORD_WEAK_RATIO * second)):
            return []
        floor = min(self.KEYWORD_MIN_SCORE, top)
        return [self._as_result(self.documents[j], kw[j]) for j in order[:top_k] if kw[j] >= floor]

    def notes_for(self, user_query: str, ultra_low_latency: bool = False) -> str:
        """The reference notes (and how to use them) for one question; "" when no card fits.

        These change with every question, so they go at the END of the conversation, not in the system prompt: the
        start of the prompt then stays identical from turn to turn and the model reuses what it already read.
        """
        relevant_docs = self.search(user_query, top_k=2)
        if not relevant_docs:
            return "\n\nIMPORTANT: Give a concise 1-2 sentence answer. Be brief and direct." if ultra_low_latency else ""
        rag_context = "\n\nREFERENCE NOTES (reliable, from first-aid and survival guides):\n"
        for i, doc in enumerate(relevant_docs, 1):
            rag_context += f"[{i}] {doc['title']}\n{doc['content']}\n\n"
        rag_context += "END OF NOTES.\n"
        instructions = self.NOTES_INSTRUCTIONS
        if ultra_low_latency:
            instructions += " Emergency: be brief and direct."
        return rag_context + instructions

    def augment_prompt(self, user_query: str, system_prompt: str, ultra_low_latency: bool = False) -> str:
        """The system prompt followed by this question's notes (same text as notes_for)."""
        return system_prompt + self.notes_for(user_query, ultra_low_latency)

    def get_manual_list(self) -> List[str]:
        """Get list of available survival manuals"""
        return list(self.manual_metadata.keys())

    def get_categories(self) -> List[str]:
        """Get list of survival topic categories"""
        categories = set()
        for manual in self.manual_metadata.values():
            categories.update(manual.get('categories', []))
        return sorted(list(categories))

    def get_stats(self) -> Dict[str, Any]:
        """Get statistics about the knowledge base"""
        return {
            'total_manuals': len(self.manual_metadata),
            'total_chunks': len(self.documents),
            'categories': self.get_categories(),
            'manuals': self.get_manual_list()
        }
