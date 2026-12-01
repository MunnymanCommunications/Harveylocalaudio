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
from typing import Any, Callable, Dict, List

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
def system_status() -> str:
    lines = []
    lines.append(f"CPU: {psutil.cpu_count()} cores, {psutil.cpu_percent(interval=0.3)}% busy")
    try:
        temps = psutil.sensors_temperatures()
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
    disk = shutil.disk_usage("/")
    lines.append(f"Disk (storage): {disk.free / 2**30:.0f} GB free of {disk.total / 2**30:.0f} GB")
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        for row in out.splitlines():
            name, util, used, total, temp = [x.strip() for x in row.split(",")]
            lines.append(f"GPU: {name}, {util}% busy, {int(used) / 1024:.1f} of {int(total) / 1024:.1f} GB "
                         f"memory used, {temp} C")
    except Exception:
        lines.append("GPU: not available")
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
        "worth remembering, or when the user corrects a fact (save the corrected value under the same topic).",
        {"topic": {"type": "string", "description": "Short label, e.g. 'Catalina birthday'"},
         "fact": {"type": "string", "description": "The fact itself, e.g. 'November 26, 1998'"}},
        ["topic", "fact"]),
    _fn("delete_memory", "Forget a remembered fact.",
        {"topic": {"type": "string"}}, ["topic"]),
    _fn("list_files", "List files in Harvey's workspace folder.",
        {"path": {"type": "string", "description": "Folder inside the workspace, default '.'"}}),
    _fn("read_file", "Read a text file from Harvey's workspace folder.",
        {"path": {"type": "string"}}, ["path"]),
    _fn("write_file", "Write a text file into Harvey's workspace folder.",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
]


class AgentTools:
    """Runs the tools the model asks for. File tools stay inside the existing sandbox."""

    def __init__(self, tool_manager, memory_manager):
        self.tm = tool_manager
        self.memory = memory_manager
        self._impl: Dict[str, Callable[..., str]] = {
            "calculator": lambda expression="", **_: calculate(expression),
            "get_datetime": lambda **_: self.tm.get_datetime(),
            "system_status": lambda **_: system_status(),
            "save_memory": lambda topic="", fact="", **_: self.memory.remember(topic, fact),
            "delete_memory": lambda topic="", **_: self.memory.forget(topic),
            "list_files": lambda path=".", **_: self.tm.list_files(path=path),
            "read_file": lambda path="", **_: self.tm.read_file(path=path),
            "write_file": lambda path="", content="", **_: self.tm.write_file(path=path, content=content),
        }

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
