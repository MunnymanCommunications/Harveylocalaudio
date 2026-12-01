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

    def __init__(self, manuals_dir: str = "survival_manuals"):
        self.manuals_dir = Path(manuals_dir)
        self.index = None
        self.documents = []
        self.manual_metadata = {}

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

    def search(self, query: str, top_k: int = 3, min_score: float = 4.0) -> List[Dict[str, Any]]:
        """
        Find the cards that best match a question. Words are lower-cased, filler words are dropped, word endings are
        trimmed (bleeding, bleeds -> bleed), and title / keyword matches count for more than body matches.
        Returns [] when nothing matches well enough, so unrelated chat is never given reference material.
        """
        if not self.documents:
            return []
        self._prepare()
        q = [t for t in _tokens(query)]
        if not q:
            return []
        scored = []
        for doc, w in zip(self.documents, self._weighted):
            score = 0.0
            for tok in set(q):
                tf = w.get(tok, 0.0)
                if tf:
                    score += self._idf.get(tok, 1.0) * (tf / (tf + 2.0)) * 3.0
            if score >= min_score:
                scored.append({
                    'content': doc.get('content', ''),
                    'title': doc.get('title', ''),
                    'manual': doc.get('manual', 'Unknown'),
                    'page': doc.get('page'),
                    'score': round(score, 2),
                })
        scored.sort(key=lambda x: x['score'], reverse=True)
        return scored[:top_k]

    def augment_prompt(
        self,
        user_query: str,
        system_prompt: str,
        ultra_low_latency: bool = False
    ) -> str:
        """
        Augment the system prompt with relevant survival knowledge

        Args:
            user_query: User's question
            system_prompt: Original system prompt
            ultra_low_latency: If True, request 1-2 sentence answers

        Returns:
            Enhanced system prompt with survival knowledge context
        """
        # Search for relevant manual content
        relevant_docs = self.search(user_query, top_k=2)

        if not relevant_docs:
            if ultra_low_latency:
                return system_prompt + "\n\nIMPORTANT: Give a concise 1-2 sentence answer. Be brief and direct."
            return system_prompt

        rag_context = "\n\nREFERENCE NOTES (reliable, from first-aid and survival guides):\n"
        for i, doc in enumerate(relevant_docs, 1):
            rag_context += f"[{i}] {doc['title']}\n{doc['content']}\n\n"
        rag_context += "END OF NOTES.\n"

        instructions = (
            "Answer from the notes above. Give the most important action first, in plain words, then the next steps in order. "
            "Use the exact numbers, doses and warnings in the notes; do not invent or change them. "
            "If the notes do not cover the question, say what you are sure of and what you are not."
        )
        if ultra_low_latency:
            instructions += " Emergency: be brief and direct."

        return system_prompt + rag_context + instructions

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
