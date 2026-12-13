"""
Harvey iO native tool calling.

Instead of [TOOL: ...] tags that ran *after* the reply was spoken (so Harvey never saw the
result), the model now asks for a tool through Ollama's tool-calling API, gets the result, and
then answers with it. Everything here runs locally; nothing needs the internet.
"""
import ast
import json
import logging
import math
import operator
import shutil
import subprocess
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import psutil

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- calculator
_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {
    "sqrt": math.sqrt, "abs": abs, "round": round, "floor": math.floor, "ceil": math.ceil,
    "log": math.log, "log10": math.log10, "exp": math.exp,
    "sin": lambda x: math.sin(math.radians(x)), "cos": lambda x: math.cos(math.radians(x)),
    "tan": lambda x: math.tan(math.radians(x)),
    "min": min, "max": max,
}
_CONSTS = {"pi": math.pi, "e": math.e}


def _eval_node(node):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("exponent too large")
        return _BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in _FUNCS and not node.keywords):
        return _FUNCS[node.func.id](*[_eval_node(a) for a in node.args])
    raise ValueError("only numbers, + - * / // % ** and basic math functions are allowed")


def calculate(expression: str) -> str:
    """Safely evaluate arithmetic (no eval(); only numbers and math functions)."""
    expr = (expression or "").replace("^", "**").replace("×", "*").replace("÷", "/").replace(",", "")
    expr = expr.replace("x", "*") if all(c in "0123456789.x +-*/()" for c in expr) else expr
    if expr.strip().endswith("%"):
        expr = f"({expr.strip()[:-1]})/100"
    if len(expr) > 200:
        return "Error: expression too long"
    try:
        value = _eval_node(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return "Error: division by zero"
    except Exception as e:
        return f"Error: could not calculate '{expression}': {e}"
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            value = int(value)
        else:
            value = round(value, 4)
    if isinstance(value, int):
        return f"{expression} = {value:,}"
    return f"{expression} = " + f"{value:,.4f}".rstrip("0").rstrip(".")


# Spoken arithmetic ("1234 times 5678 divided by 3") -> expression, so maths never depends on the
# model deciding to call the calculator.
_WORD_OPS = [
    (r"\bmultiplied by\b|\btimes\b|\bx\b(?=\s*\d)", "*"),
    (r"\bdivided by\b|\bover\b(?=\s*\d)", "/"),
    (r"\bplus\b|\badded to\b", "+"),
    (r"\bminus\b|\btake away\b", "-"),
    (r"\bto the power of\b|\braised to\b", "**"),
    (r"\bsquared\b", "**2"),
    (r"\bcubed\b", "**3"),
    (r"\bpercent of\b|% of\b", "/100*"),
]


def spoken_math(text: str):
    """Return (expression, result) if the text contains arithmetic, else None."""
    import re
    t = text.lower().replace(",", "")
    # A hyphen between digits is a phone number, date or range, not a subtraction.
    t = re.sub(r"(\d)-(?=\d)", r"\1 ~ ", t)
    t = re.sub(r"(?:the )?square root of\s*([\d.]+)", r"√(\1)", t)
    for pattern, op in _WORD_OPS:
        t = re.sub(pattern, f" {op} ", t)
    best = None
    # Runs of digits, operators, brackets and √ only (no letters, so "is"/"what" never leak in).
    for m in re.finditer(r"[\d.()\s+\-*/√]+", t):
        expr = re.sub(r"\s+", "", m.group(0)).strip("+-*/.")
        if re.search(r"\d", expr) and re.search(r"\d[-+*/]|\)[-+*/]|√", expr):
            if best is None or len(expr) > len(best):
                best = expr
    if not best:
        return None
    result = calculate(best.replace("√", "sqrt"))
    return None if result.startswith("Error") else (best, result)


# ---------------------------------------------------------------- system status
def _cpu_name() -> str:
    import platform
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True,
                                 text=True, timeout=3).stdout.strip()
            if out:
                return out
        elif platform.system() == "Linux":
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return platform.processor() or platform.machine()


def _gpu_lines() -> List[str]:
    """NVIDIA via nvidia-smi if present; Apple Silicon reports its unified memory; else nothing."""
    import platform
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            out = subprocess.run(
                [nvidia_smi, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5).stdout.strip()
            lines = []
            for row in out.splitlines():
                name, util, used, total, temp = [x.strip() for x in row.split(",")]
                lines.append(f"GPU: {name}, {util}% busy, {int(used) / 1024:.1f} of {int(total) / 1024:.1f} GB "
                             f"memory used, {temp} C")
            if lines:
                return lines
        except Exception:
            pass
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return ["GPU: Apple Silicon integrated GPU. It shares the unified memory (the RAM above) with the CPU; "
                "macOS does not report its load or temperature without admin rights."]
    return ["GPU: no NVIDIA or Apple GPU detected (the AI runs on the CPU)"]


def system_status() -> str:
    lines = []
    try:
        lines.append(f"CPU: {_cpu_name()}, {psutil.cpu_count()} cores, {psutil.cpu_percent(interval=0.3)}% busy")
    except Exception:
        lines.append(f"CPU: {psutil.cpu_count()} cores")
    try:
        temps = psutil.sensors_temperatures()  # missing on macOS -> AttributeError
        cores = temps.get("coretemp") or temps.get("k10temp") or []
        pkg = next((t for t in cores if "package" in (t.label or "").lower() or "tctl" in (t.label or "").lower()),
                   cores[0] if cores else None)
        if pkg is not None:
            lines.append(f"CPU temperature: {pkg.current:.0f} C")
    except Exception:
        pass
    mem = psutil.virtual_memory()
    lines.append(f"RAM (memory): {mem.available / 2**30:.1f} GB free of {mem.total / 2**30:.1f} GB "
                 f"({mem.percent}% in use)")
    try:
        import os
        disk_path = os.environ.get("LANTERN_HOME") or "/"
        disk = shutil.disk_usage(disk_path if os.path.exists(disk_path) else "/")
        lines.append(f"Disk (storage): {disk.free / 2**30:.0f} GB free of {disk.total / 2**30:.0f} GB")
    except Exception:
        pass
    try:
        battery = psutil.sensors_battery()
        if battery is not None:
            lines.append(f"Battery: {battery.percent:.0f}%{' (charging)' if battery.power_plugged else ''}")
    except Exception:
        pass
    lines.extend(_gpu_lines())
    return "\n".join(lines)


# ---------------------------------------------------------------- schemas
def _fn(name: str, description: str, props: Dict[str, Any] = None, required: List[str] = None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


TOOL_SCHEMAS = [
    _fn("calculator", "Do exact arithmetic. Always use this for any calculation instead of working it out yourself.",
        {"expression": {"type": "string", "description": "Arithmetic, e.g. (1250*0.15)+40 or sqrt(2)"}},
        ["expression"]),
    _fn("get_datetime", "Get the current local date and time."),
    _fn("system_status", "Get live CPU, RAM, disk and GPU usage of this computer."),
    _fn("save_memory", "Permanently remember a fact about the user or their world. Use when told something "
        "worth remembering, or when the user corrects or updates a fact (save the new value under the same topic; "
        "it replaces the old one).",
        {"topic": {"type": "string", "description": "Short label, e.g. 'Mum birthday'"},
         "fact": {"type": "string", "description": "The fact itself, e.g. 'March 3'"}},
        ["topic", "fact"]),
    _fn("delete_memory", "Forget a remembered fact when the user asks you to forget or delete it.",
        {"topic": {"type": "string", "description": "The topic of the fact to forget, e.g. 'spare key'"}},
        ["topic"]),
    _fn("search_memory", "Look up remembered facts about something (people, places, plans, numbers) "
        "when they are not already in your list of facts.",
        {"query": {"type": "string", "description": "What to look for, e.g. 'Mum birthday'"}},
        ["query"]),
    _fn("list_files", "List files in Harvey's workspace folder.",
        {"path": {"type": "string", "description": "Folder inside the workspace, default '.'"}}),
    _fn("read_file", "Read a text file from Harvey's workspace folder.",
        {"path": {"type": "string"}}, ["path"]),
    _fn("write_file", "Write a text file into Harvey's workspace folder.",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
]


LIBRARY_TOOL_SCHEMAS = [
    _fn("search_library", "Search the offline survival and medical library on this computer (encyclopedia articles, "
        "military medical manuals, preparedness guides). Use it for any first aid, medical, water, food, shelter or "
        "survival question you are not completely sure about. The best page opens on the user's screen.",
        {"query": {"type": "string", "description": "Key words, e.g. 'tourniquet' or 'purify water'"}}, ["query"]),
    _fn("open_library_page", "Read a library page and show it on the user's screen. Leave the title empty to read the page "
        "that is already open (use it when the user asks what the page says); give a title to open and read another one. "
        "Use 'about' to find the parts of a long page that answer a question.",
        {"title": {"type": "string", "description": "The page title or topic, e.g. 'Emergency tourniquet'; empty = the open page"},
         "about": {"type": "string", "description": "What to look for in the page, e.g. 'how long to keep pressing'"}}),
]


# How much of a library page the model gets to read (characters; about 4 per word-piece). A slow computer reads
# these before it answers, so they are kept to the start of the article, where the answer usually is.
PAGE_CHARS_SEARCH = 1500
PAGE_CHARS_OPEN = 2500


class AgentTools:
    """Runs the tools the model asks for. File tools stay inside the existing sandbox."""

    _STOP = {"the", "my", "and", "for", "about", "where", "what", "that", "this", "all", "its", "your",
             "info", "fact", "facts", "memory", "details", "detail", "thing", "stuff"}

    @classmethod
    def _stems(cls, text: str) -> set:
        import re
        return {w[:5] for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in cls._STOP}

    def _forget(self, topic: str) -> str:
        """Forget a topic. Small models often shorten the name ("spare key" for "spare truck key"),
        so when nothing matches exactly, delete the one saved topic that contains all its words."""
        out = self.memory.forget(topic)
        if not str(out).startswith("No memory found"):
            return out
        want = self._stems(topic)
        if not want:
            return out
        hits = [t for t in self.memory.list_all() if want <= self._stems(t)]
        if len(hits) == 1:
            return self.memory.forget(hits[0])
        if len(hits) > 1:
            return f"Several remembered topics match '{topic}': {', '.join(hits[:6])}. Ask which one to forget."
        return out

    def __init__(self, tool_manager, memory_manager, library=None):
        self.tm = tool_manager
        self.memory = memory_manager
        self.library = library
        self.ui_events: List[Dict[str, Any]] = []      # things for the page to show (e.g. open a library page)
        self.current_page: Optional[Dict[str, Any]] = None   # the library page open on the user's screen
        self._impl: Dict[str, Callable[..., str]] = {
            "calculator": lambda expression="", **_: calculate(expression),
            "get_datetime": lambda **_: self.tm.get_datetime(),
            "system_status": lambda **_: system_status(),
            "save_memory": lambda topic="", fact="", **_: self.memory.remember(topic, fact),
            "delete_memory": lambda topic="", **_: self._forget(topic),
            "search_memory": lambda query="", **_: self.memory.search_text(query),
            "list_files": lambda path=".", **_: self.tm.list_files(path=path),
            "read_file": lambda path="", **_: self.tm.read_file(path=path),
            "write_file": lambda path="", content="", **_: self.tm.write_file(path=path, content=content),
            "search_library": lambda query="", **_: self._search_library(query),
            "open_library_page": lambda title="", about="", **_: self._open_library_page(title, about),
        }

    # ---- offline library (Kiwix)
    def page_excerpt(self, page: Dict[str, Any], question: str, total: int, lead: bool = True) -> str:
        """What the model reads of a page: its first words, then the parts of the whole page that match the question.
        With lead=False only the matching parts (empty when nothing in the page matches)."""
        start = ""
        if lead:
            start = self.library.page_text(page["url"], min(700, total // 2))
        more = self.library.best_passages(page["url"], question, max(total - len(start), 200), skip=start)
        return "\n".join(([start] if start else []) + more).strip()

    def _search_library(self, query: str) -> str:
        if not self.library or not self.library.available():
            return "The offline library is not available right now."
        results = self.library.search(query, limit=3)
        if not results:
            return f"The library has nothing on '{query}'. Answer from what you know and say you are not sure."
        self.ui_events.append({"type": "library_results", "query": query, "results": results, "open": results[0]["url"]})
        self.current_page = results[0]
        top = results[0]
        text = self.page_excerpt(top, query, PAGE_CHARS_SEARCH) or top["snippet"]
        lines = [f"First page, '{top['title']}' ({top['book']}), now open on the user's screen. What it says:\n{text}"]
        if len(results) > 1:
            lines.append("Other pages that may help: " + "; ".join(f"'{r['title']}'" for r in results[1:]))
        return ("\n".join(lines) + "\nAnswer from the text above, keep any numbers and warnings exactly, and say which page "
                "you used. If the page does not answer the question, say so and answer from what you know, saying you are not sure.")

    def _open_library_page(self, title: str, about: str = "") -> str:
        if not self.library or not self.library.available():
            return "The offline library is not available right now."
        title = (title or "").strip()
        if title:
            results = self.library.search(title, limit=1)
            if not results:
                return f"No library page found for '{title}'."
            page = results[0]
            self.ui_events.append({"type": "library_results", "query": title, "results": results, "open": page["url"]})
            self.current_page = page
        elif self.current_page:
            page = self.current_page
        else:
            return "No library page is open yet. Call search_library with key words, or give a title."
        text = (self.page_excerpt(page, about, PAGE_CHARS_OPEN) if (about or "").strip()
                else self.library.page_text(page["url"], PAGE_CHARS_OPEN))
        if not text:
            return f"Opened '{page['title']}' ({page['book']}) on the user's screen, but its text could not be read."
        return (f"'{page['title']}' ({page['book']}) is open on the user's screen. What it says:\n{text}\n"
                "Answer from this text, keep any numbers and warnings exactly.")

    def take_ui_events(self) -> List[Dict[str, Any]]:
        events, self.ui_events = self.ui_events, []
        return events

    def run(self, name: str, arguments: Any) -> str:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                arguments = {}
        arguments = arguments if isinstance(arguments, dict) else {}
        # Some small models (nemotron-mini) nest the real arguments one level down:
        # {"arguments": {...}, "type": "save_memory"}
        if isinstance(arguments.get("arguments"), dict):
            arguments = arguments["arguments"]
        impl = self._impl.get(name)
        if impl is None:
            result = f"Error: unknown tool '{name}'"
        else:
            try:
                result = str(impl(**arguments))
            except Exception as e:
                result = f"Error running {name}: {e}"
        logger.info(f"🔧 tool {name}({json.dumps(arguments)[:200]}) -> {result[:200]!r}")
        self.tm._audit(name, arguments, result[:300], result.startswith("Error"))
        return result
