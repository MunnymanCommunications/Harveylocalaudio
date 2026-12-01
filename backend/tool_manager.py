"""
Harvey iO Tool Manager
Provides basic system tools that Harvey can invoke on any computer.
Tools are triggered by special command tags in Harvey's responses.
"""

import json
import logging
import logging.handlers
import os
import platform
import shlex
import shutil
import subprocess
import psutil
from datetime import datetime, timezone
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

# Only commands with no meaningful path argument are allowed via run_command.
# Deliberately excludes anything that takes a path (ls, cat, head, tail, du,
# wc, git, ...) - cwd confinement doesn't stop "cat /etc/passwd" or
# "ls ~/.ssh" since those follow the absolute path they're given, not cwd.
# That file access already exists safely, sandboxed, via list_files/read_file -
# duplicating it here via run_command would just reopen the hole.
# shell=False means shell metacharacters (;, |, &&, backticks, $(), redirects)
# are never interpreted either - args go to the program literally.
ALLOWED_COMMANDS = {
    'df', 'free', 'ps', 'uptime', 'whoami', 'uname', 'date', 'pwd',
    'nproc', 'lscpu', 'echo',
}


class ToolManager:
    """Manages basic system tools Harvey can use.

    read_file/write_file/list_files/run_command are confined to a dedicated
    sandbox directory so Harvey can never touch the rest of the machine -
    this matters because this tool is reachable by anyone who can open a
    chat session, not just Nicholas.
    """

    def __init__(self):
        import lantern_env
        data = lantern_env.data_dir()  # Lantern mode: everything written lives in $LANTERN_DATA
        workspace = str(data / "workspace") if data else "~/harvey_workspace"
        self.sandbox_root = os.path.realpath(os.path.expanduser(workspace))
        os.makedirs(self.sandbox_root, exist_ok=True)

        # Dedicated, append-only audit trail of every tool call (including
        # blocked/denied ones) - separate file from the general app log so it
        # survives independent of log-level changes and isn't buried in
        # routine INFO noise. One JSON object per line for easy grepping.
        logs_dir = str(lantern_env.logs_dir() or os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
        os.makedirs(logs_dir, exist_ok=True)
        self.audit_logger = logging.getLogger("harvey.tool_audit")
        self.audit_logger.setLevel(logging.INFO)
        self.audit_logger.propagate = False
        if not self.audit_logger.handlers:
            handler = logging.handlers.RotatingFileHandler(
                os.path.join(logs_dir, "harvey-io-tool-audit.log" if data else "tool_audit.log"),
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self.audit_logger.addHandler(handler)

        self.available_tools = {
            "datetime": self.get_datetime,
            "system_info": self.get_system_info,
            "disk_usage": self.get_disk_usage,
            "memory_usage": self.get_memory_usage,
            "network_interfaces": self.get_network_interfaces,
            "list_files": self.list_files,
            "read_file": self.read_file,
            "write_file": self.write_file,
            "run_command": self.run_command,
            "cpu_info": self.get_cpu_info,
            "uptime": self.get_uptime,
            "weather_from_system": self.get_weather_hint,
        }

    def get_datetime(self, **kwargs) -> str:
        """Get current date and time"""
        now = datetime.now()
        return now.strftime("%A, %B %d, %Y at %I:%M:%S %p %Z").strip()

    def get_system_info(self, **kwargs) -> str:
        """Get basic system information"""
        info = {
            "hostname": platform.node(),
            "os": f"{platform.system()} {platform.release()}",
            "architecture": platform.machine(),
            "python": platform.python_version(),
            "processor": platform.processor() or "unknown",
        }
        return "\n".join(f"{k}: {v}" for k, v in info.items())

    def get_disk_usage(self, path: str = "/", **kwargs) -> str:
        """Get disk usage for a path"""
        try:
            usage = shutil.disk_usage(path)
            total_gb = usage.total / (1024 ** 3)
            used_gb = usage.used / (1024 ** 3)
            free_gb = usage.free / (1024 ** 3)
            percent = (usage.used / usage.total) * 100
            return f"Disk ({path}): {used_gb:.1f}GB used / {total_gb:.1f}GB total ({percent:.1f}% used, {free_gb:.1f}GB free)"
        except Exception as e:
            return f"Error getting disk usage: {e}"

    def get_memory_usage(self, **kwargs) -> str:
        """Get RAM usage"""
        try:
            mem = psutil.virtual_memory()
            total_gb = mem.total / (1024 ** 3)
            used_gb = mem.used / (1024 ** 3)
            available_gb = mem.available / (1024 ** 3)
            return f"RAM: {used_gb:.1f}GB used / {total_gb:.1f}GB total ({mem.percent}% used, {available_gb:.1f}GB available)"
        except Exception as e:
            return f"Error getting memory: {e}"

    def get_network_interfaces(self, **kwargs) -> str:
        """Get network interface info"""
        try:
            interfaces = psutil.net_if_addrs()
            result = []
            for name, addrs in interfaces.items():
                for addr in addrs:
                    if addr.family.name == 'AF_INET':
                        result.append(f"{name}: {addr.address}")
            return "\n".join(result) if result else "No network interfaces found"
        except Exception as e:
            return f"Error getting network info: {e}"

    def _resolve_in_sandbox(self, path: str) -> Optional[str]:
        """Resolve a user-supplied path to an absolute path, confined to
        self.sandbox_root. Returns None if the path escapes the sandbox
        (via .., an absolute path elsewhere, or a symlink pointing out)."""
        if not path or path == ".":
            return self.sandbox_root
        # Treat the path as relative to the sandbox even if it looks absolute -
        # otherwise "/etc/passwd" would resolve to itself instead of being contained.
        candidate = os.path.join(self.sandbox_root, path.lstrip("/"))
        resolved = os.path.realpath(candidate)
        if resolved != self.sandbox_root and not resolved.startswith(self.sandbox_root + os.sep):
            return None
        return resolved

    def list_files(self, path: str = ".", **kwargs) -> str:
        """List files in a directory (confined to the Harvey workspace sandbox)"""
        try:
            resolved = self._resolve_in_sandbox(path)
            if resolved is None:
                return f"Access denied: '{path}' is outside the Harvey workspace sandbox ({self.sandbox_root})"
            path = resolved
            if not os.path.isdir(path):
                return f"Not a directory: {path}"
            entries = sorted(os.listdir(path))[:50]  # Limit to 50 entries
            result = []
            for entry in entries:
                full_path = os.path.join(path, entry)
                if os.path.isdir(full_path):
                    result.append(f"[DIR]  {entry}/")
                else:
                    size = os.path.getsize(full_path)
                    if size < 1024:
                        size_str = f"{size}B"
                    elif size < 1024 * 1024:
                        size_str = f"{size/1024:.1f}KB"
                    else:
                        size_str = f"{size/(1024*1024):.1f}MB"
                    result.append(f"[FILE] {entry} ({size_str})")
            return "\n".join(result) if result else "Empty directory"
        except PermissionError:
            return f"Permission denied: {path}"
        except Exception as e:
            return f"Error listing files: {e}"

    def read_file(self, path: str = "", **kwargs) -> str:
        """Read a text file (first 200 lines max, confined to the Harvey workspace sandbox)"""
        try:
            resolved = self._resolve_in_sandbox(path)
            if resolved is None:
                return f"Access denied: '{path}' is outside the Harvey workspace sandbox ({self.sandbox_root})"
            path = resolved
            if not os.path.isfile(path):
                return f"File not found: {path}"
            with open(path, 'r', errors='replace') as f:
                lines = f.readlines()[:200]
            return "".join(lines)
        except PermissionError:
            return f"Permission denied: {path}"
        except Exception as e:
            return f"Error reading file: {e}"

    def write_file(self, path: str = "", content: str = "", **kwargs) -> str:
        """Write content to a file (confined to the Harvey workspace sandbox)"""
        try:
            resolved = self._resolve_in_sandbox(path)
            if resolved is None:
                return f"Access denied: '{path}' is outside the Harvey workspace sandbox ({self.sandbox_root})"
            path = resolved
            os.makedirs(os.path.dirname(path) or self.sandbox_root, exist_ok=True)
            with open(path, 'w') as f:
                f.write(content)
            return f"Written {len(content)} characters to {path}"
        except PermissionError:
            return f"Permission denied: {path}"
        except Exception as e:
            return f"Error writing file: {e}"

    def run_command(self, command: str = "", **kwargs) -> str:
        """Run a read-only, non-destructive command, confined to the Harvey
        workspace sandbox. Only command names in ALLOWED_COMMANDS are
        permitted, and shell=False means shell metacharacters (;, |, &&,
        backticks, $(), redirects, globs) are never interpreted - args are
        passed to the program literally, so there's no injection path."""
        if not command:
            return "No command provided"

        try:
            args = shlex.split(command)
        except ValueError as e:
            return f"Could not parse command: {e}"

        if not args:
            return "No command provided"

        if args[0] not in ALLOWED_COMMANDS:
            return (f"Blocked: '{args[0]}' is not in the allowed command list. "
                    f"Allowed: {', '.join(sorted(ALLOWED_COMMANDS))}")

        try:
            result = subprocess.run(
                args,
                shell=False,
                capture_output=True,
                text=True,
                timeout=30,
                cwd=self.sandbox_root
            )
            output = result.stdout
            if result.stderr:
                output += f"\nSTDERR: {result.stderr}"
            if result.returncode != 0:
                output += f"\nExit code: {result.returncode}"
            # Limit output length
            if len(output) > 2000:
                output = output[:2000] + "\n... (output truncated)"
            return output.strip() if output.strip() else "(no output)"
        except subprocess.TimeoutExpired:
            return "Command timed out (30s limit)"
        except Exception as e:
            return f"Error running command: {e}"

    def get_cpu_info(self, **kwargs) -> str:
        """Get CPU info"""
        try:
            cpu_percent = psutil.cpu_percent(interval=0.5)
            cpu_count = psutil.cpu_count()
            cpu_freq = psutil.cpu_freq()
            freq_str = f"{cpu_freq.current:.0f}MHz" if cpu_freq else "unknown"
            return f"CPU: {cpu_count} cores @ {freq_str}, {cpu_percent}% usage"
        except Exception as e:
            return f"Error getting CPU info: {e}"

    def get_uptime(self, **kwargs) -> str:
        """Get system uptime"""
        try:
            boot_time = datetime.fromtimestamp(psutil.boot_time())
            uptime = datetime.now() - boot_time
            days = uptime.days
            hours, remainder = divmod(uptime.seconds, 3600)
            minutes, _ = divmod(remainder, 60)
            return f"System up for {days}d {hours}h {minutes}m (booted: {boot_time.strftime('%Y-%m-%d %H:%M')})"
        except Exception as e:
            return f"Error getting uptime: {e}"

    def get_weather_hint(self, **kwargs) -> str:
        """Attempt to get weather from system timezone/locale (offline hint only)"""
        try:
            import time
            tz = time.tzname
            return f"Timezone: {tz[0]} (DST: {tz[1] if len(tz) > 1 else 'N/A'}). No internet access for live weather."
        except Exception as e:
            return f"Cannot determine weather info: {e}"

    def execute_tool(self, tool_name: str, params: Dict[str, str] = None) -> str:
        """Execute a tool by name"""
        params = params or {}
        tool_func = self.available_tools.get(tool_name)

        if not tool_func:
            result = f"Unknown tool: {tool_name}. Available: {', '.join(self.available_tools.keys())}"
            self._audit(tool_name, params, result, error=False)
            return result

        try:
            result = tool_func(**params)
            logger.info(f"Tool '{tool_name}' executed: {result[:100]}...")
            self._audit(tool_name, params, result, error=False)
            return result
        except Exception as e:
            logger.error(f"Tool '{tool_name}' failed: {e}")
            result = f"Tool error: {e}"
            self._audit(tool_name, params, result, error=True)
            return result

    def _audit(self, tool_name: str, params: Dict[str, str], result: str, error: bool) -> None:
        """Append one record to the tool audit log, success, denial, or error alike."""
        try:
            self.audit_logger.info(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(),
                "tool": tool_name,
                "params": params,
                "result_preview": result[:300],
                "error": error,
            }))
        except Exception as e:
            logger.error(f"Failed to write tool audit entry: {e}")

    def get_tool_list(self) -> str:
        """Get formatted list of available tools"""
        tools = [
            "datetime - Get current date and time",
            "system_info - Get OS, hostname, architecture",
            "disk_usage - Check disk space (param: path)",
            "memory_usage - Check RAM usage",
            "network_interfaces - List network IPs",
            f"list_files - List directory contents, confined to {self.sandbox_root} (param: path)",
            f"read_file - Read a text file, confined to {self.sandbox_root} (param: path)",
            f"write_file - Write to a file, confined to {self.sandbox_root} (params: path, content)",
            f"run_command - Run a read-only command ({', '.join(sorted(ALLOWED_COMMANDS))} only), confined to {self.sandbox_root} (param: command)",
            "cpu_info - Get CPU details and usage",
            "uptime - Get system uptime",
        ]
        return "\n".join(f"  - {t}" for t in tools)
