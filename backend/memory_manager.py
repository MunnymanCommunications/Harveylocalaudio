"""
Harvey iO Memory Manager
Persistent memory system that allows Harvey to remember, recall, and forget information.
Stored as a simple JSON file on disk.
"""

import json
import logging
import os
from datetime import datetime
from typing import Dict, Any, Optional, List

logger = logging.getLogger(__name__)

MEMORY_FILE = os.path.join(os.path.dirname(__file__), "harvey_memory.json")


class MemoryManager:
    """Manages Harvey's persistent memory file"""

    def __init__(self, memory_path: str = MEMORY_FILE):
        self.memory_path = memory_path
        self.memory: Dict[str, Any] = {}
        self._load()

    def _load(self):
        """Load memory from disk"""
        if os.path.exists(self.memory_path):
            try:
                with open(self.memory_path, 'r') as f:
                    self.memory = json.load(f)
                logger.info(f"Loaded {len(self.memory)} memory entries")
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Failed to load memory file: {e}")
                self.memory = {}
        else:
            self.memory = {}
            self._save()
            logger.info("Created new memory file")

    def _save(self):
        """Save memory to disk"""
        try:
            with open(self.memory_path, 'w') as f:
                json.dump(self.memory, f, indent=2, default=str)
            logger.info(f"Memory saved ({len(self.memory)} entries)")
        except IOError as e:
            logger.error(f"Failed to save memory: {e}")

    def remember(self, key: str, value: str) -> str:
        """Store a memory entry"""
        key = key.strip()
        self.memory[key] = {
            "value": value.strip(),
            "saved_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat()
        }
        self._save()
        logger.info(f"Memory saved: '{key}'")
        return f"Remembered: {key}"

    def recall(self, key: str) -> Optional[str]:
        """Recall a specific memory entry"""
        key = key.strip()
        entry = self.memory.get(key)
        if entry:
            return entry["value"]
        # Try partial match
        for k, v in self.memory.items():
            if key.lower() in k.lower():
                return f"{k}: {v['value']}"
        return None

    def forget(self, key: str) -> str:
        """Delete a memory entry"""
        key = key.strip()
        if key in self.memory:
            del self.memory[key]
            self._save()
            logger.info(f"Memory deleted: '{key}'")
            return f"Forgot: {key}"
        # Try partial match
        to_delete = [k for k in self.memory if key.lower() in k.lower()]
        if to_delete:
            for k in to_delete:
                del self.memory[k]
            self._save()
            return f"Forgot {len(to_delete)} entries matching '{key}'"
        return f"No memory found for '{key}'"

    def list_all(self) -> List[str]:
        """List all memory keys"""
        return list(self.memory.keys())

    def get_memory_context(self, max_entries: int = 50) -> str:
        """
        Get a formatted string of all memories for injection into the system prompt.
        Keeps it concise to avoid bloating the context window.
        """
        if not self.memory:
            return ""

        lines = []
        entries = list(self.memory.items())[:max_entries]
        for key, entry in entries:
            value = entry["value"] if isinstance(entry, dict) else str(entry)
            lines.append(f"- {key}: {value}")

        return "\n".join(lines)

    def get_entry_count(self) -> int:
        """Get number of memory entries"""
        return len(self.memory)
