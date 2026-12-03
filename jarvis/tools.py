"""Jarvis's local tools: the hands it uses on your computer.

Add your own with the @tool decorator, here or in a plugin file under
~/.jarvis/plugins/ (see plugins_example/). The JSON schema is built from the
function's type hints and its docstring's first paragraph becomes the description.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import platform
import re
import shlex
import shutil
import sys
import time
import typing
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import settings
from .store import memory, now_iso, tasks

MAX_OUTPUT = 30_000  # characters of tool output sent back to Claude


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    func: Callable[..., Any]
    # True, False, or a function of the input that decides per call
    needs_approval: bool | Callable[[dict], bool] = False

    def requires_approval(self, args: dict) -> bool:
        if settings.auto_approve:
            return False
        if callable(self.needs_approval):
            return bool(self.needs_approval(args))
        return bool(self.needs_approval)

    def api_definition(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            # Stream big inputs (file bodies) as they are generated; we validate below.
            "eager_input_streaming": True,
        }

    async def run(self, args: dict) -> str:
        if inspect.iscoroutinefunction(self.func):
            result = await self.func(**args)
        else:
            result = await asyncio.to_thread(self.func, **args)
        if not isinstance(result, str):
            result = json.dumps(result, indent=2, ensure_ascii=False, default=str)
        if len(result) > MAX_OUTPUT:
            result = result[:MAX_OUTPUT] + f"\n…[truncated {len(result) - MAX_OUTPUT} chars]"
        return result


REGISTRY: dict[str, Tool] = {}

_PY_TO_JSON = {str: "string", int: "integer", float: "number", bool: "boolean", dict: "object"}


def _schema_for(func: Callable) -> dict:
    hints = typing.get_type_hints(func)
    doc = inspect.getdoc(func) or ""
    arg_docs = dict(re.findall(r"^\s*(\w+):\s*(.+)$", doc.split("Args:", 1)[1], re.M)) if "Args:" in doc else {}
    props, required = {}, []
    for name, param in inspect.signature(func).parameters.items():
        ann = hints.get(name, str)
        origin = typing.get_origin(ann)
        if origin in (typing.Union, getattr(__import__("types"), "UnionType", None)):
            ann = next(a for a in typing.get_args(ann) if a is not type(None))
            origin = typing.get_origin(ann)
        if origin is list:
            item = typing.get_args(ann)[0] if typing.get_args(ann) else str
            prop = {"type": "array", "items": {"type": _PY_TO_JSON.get(item, "string")}}
        else:
            prop = {"type": _PY_TO_JSON.get(ann, "string")}
        if name in arg_docs:
            prop["description"] = arg_docs[name].strip()
        props[name] = prop
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


def tool(needs_approval: bool | Callable[[dict], bool] = False, name: str | None = None):
    """Register a function as a Jarvis tool."""

    def wrap(func: Callable) -> Callable:
        doc = inspect.getdoc(func) or func.__name__
        description = doc.split("Args:", 1)[0].strip()
        t = Tool(name or func.__name__, description, _schema_for(func), func, needs_approval)
        REGISTRY[t.name] = t
        return func

    return wrap


def validate_input(t: Tool, args: Any) -> str | None:
    """Light JSON-schema check. Returns an error message, or None if the input is fine."""
    if not isinstance(args, dict):
        return "input must be a JSON object"
    schema = t.input_schema
    for req in schema.get("required", []):
        if req not in args:
            return f"missing required field '{req}'"
    types = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
             "array": list, "object": dict}
    for key, val in args.items():
        prop = schema["properties"].get(key)
        if prop is None:
            return f"unknown field '{key}'"
        expected = types.get(prop.get("type", "string"))
        if expected and not isinstance(val, expected):
            return f"field '{key}' should be {prop['type']}"
        if prop.get("type") == "integer" and isinstance(val, bool):
            return f"field '{key}' should be integer"
    return None


def resolve(path: str) -> Path:
    p = Path(os.path.expandvars(path)).expanduser()
    if not p.is_absolute():
        p = settings.workdir / p
    return p.resolve()


# ───────────────────────────── shell ──────────────────────────────

_SAFE_COMMANDS = {
    "ls", "pwd", "cat", "head", "tail", "wc", "grep", "rg", "find", "echo", "date", "whoami",
    "uname", "df", "du", "ps", "uptime", "which", "file", "stat", "tree", "hostname",
    "free", "top", "python3", "python", "node", "git",
}
_SAFE_GIT = {"status", "log", "diff", "show", "branch", "remote"}
_SHELL_META = re.compile(r"[;&|<>`$(){}\n]")


def _shell_needs_approval(args: dict) -> bool:
    cmd = args.get("command", "")
    if _SHELL_META.search(cmd):
        return True
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return True
    if not parts or parts[0] not in _SAFE_COMMANDS:
        return True
    if parts[0] == "git":
        return len(parts) < 2 or parts[1] not in _SAFE_GIT or any(p.startswith("--output") for p in parts)
    if parts[0] in {"python", "python3", "node"}:
        return parts[1:] != ["--version"]
    if parts[0] == "find" and any(p in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"} for p in parts):
        return True
    return False


@tool(needs_approval=_shell_needs_approval)
async def run_shell(command: str, cwd: str = "", timeout_seconds: int = 120) -> str:
    """Run a shell command on the user's computer and return its output and exit code.
    Read-only commands run immediately; anything else waits for the user's approval.

    Args:
        command: The shell command to run.
        cwd: Working directory (defaults to Jarvis's working directory).
        timeout_seconds: Kill the command after this many seconds.
    """
    workdir = resolve(cwd) if cwd else settings.workdir
    proc = await asyncio.create_subprocess_shell(
        command, cwd=str(workdir),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        return f"Timed out after {timeout_seconds}s"
    text = out.decode(errors="replace")
    return f"exit code: {proc.returncode}\n{text}" if text else f"exit code: {proc.returncode}"


# ───────────────────────────── files ──────────────────────────────

@tool()
def read_file(path: str, offset: int = 1, limit: int = 400) -> str:
    """Read a text file, returning numbered lines.

    Args:
        path: File path (absolute, ~, or relative to the working directory).
        offset: First line to return, counted from 1.
        limit: Maximum number of lines to return.
    """
    p = resolve(path)
    if not p.is_file():
        return f"Error: {p} is not a file"
    lines = p.read_text(errors="replace").splitlines()
    chunk = lines[max(offset - 1, 0): offset - 1 + limit]
    body = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, start=offset))
    more = f"\n[{len(lines)} lines total]" if len(lines) > offset - 1 + limit else ""
    return body + more


@tool()
def list_dir(path: str = ".", show_hidden: bool = False) -> str:
    """List a directory's contents with sizes.

    Args:
        path: Directory path.
        show_hidden: Include dotfiles.
    """
    p = resolve(path)
    if not p.is_dir():
        return f"Error: {p} is not a directory"
    rows = []
    for child in sorted(p.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
        if child.name.startswith(".") and not show_hidden:
            continue
        if child.is_dir():
            rows.append(f"[dir]  {child.name}/")
        else:
            try:
                rows.append(f"{child.stat().st_size:>10,}  {child.name}")
            except OSError:
                rows.append(f"{'?':>10}  {child.name}")
    return f"{p}\n" + ("\n".join(rows[:500]) or "(empty)")


@tool(needs_approval=True)
def write_file(path: str, content: str) -> str:
    """Create or overwrite a text file with the given content. Needs the user's approval.

    Args:
        path: File path.
        content: The full new contents of the file.
    """
    p = resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return f"Wrote {len(content):,} chars to {p}"


@tool(needs_approval=True)
def edit_file(path: str, old_text: str, new_text: str) -> str:
    """Replace one exact, unique occurrence of old_text with new_text in a file. Needs approval.

    Args:
        path: File path.
        old_text: Exact text to find; must occur exactly once.
        new_text: Replacement text.
    """
    p = resolve(path)
    text = p.read_text()
    count = text.count(old_text)
    if count != 1:
        return f"Error: old_text found {count} times; it must occur exactly once"
    p.write_text(text.replace(old_text, new_text, 1))
    return f"Edited {p}"


# ───────────────────────────── memory ─────────────────────────────

@tool()
def remember(fact: str, tags: list[str] | None = None) -> str:
    """Save a durable fact about the user, their preferences, people, projects or routines,
    so it is available in future conversations.

    Args:
        fact: One self-contained fact, written in the third person.
        tags: Optional short keywords.
    """
    m = memory.save(fact, tags)
    return f"Remembered (id {m['id']})."


@tool()
def recall(query: str = "") -> str:
    """Search long-term memory. An empty query lists everything.

    Args:
        query: Words to look for.
    """
    hits = memory.search(query) if query else memory.all()
    return json.dumps(hits, indent=2) if hits else "No matching memories."


@tool()
def forget(memory_id: str) -> str:
    """Delete one memory by its id.

    Args:
        memory_id: The id shown by recall.
    """
    return "Forgotten." if memory.remove(memory_id) else "No memory with that id."


# ───────────────────────────── scheduling ─────────────────────────

def parse_when(when: str) -> datetime:
    when = when.strip().lower()
    m = re.fullmatch(r"in\s+(\d+)\s*(second|minute|hour|day|week)s?", when)
    if m:
        n, unit = int(m[1]), m[2]
        return datetime.now().astimezone() + timedelta(**{unit + "s": n})
    dt = datetime.fromisoformat(when.upper().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.astimezone()


@tool()
def schedule_task(prompt: str, when: str, repeat_every_minutes: int = 0, title: str = "") -> str:
    """Schedule Jarvis to carry out a prompt later, once or on repeat. When it fires, Jarvis runs
    the prompt in a new conversation and the user sees the result in the dashboard.

    Args:
        prompt: Full instruction for Jarvis to carry out at that time (self-contained).
        when: ISO 8601 local datetime like 2026-12-04T08:30, or relative like "in 20 minutes".
        repeat_every_minutes: 0 for once; e.g. 1440 for daily.
        title: Short label for the task list.
    """
    run_at = parse_when(when)
    t = tasks.add({
        "title": title or prompt[:60],
        "prompt": prompt,
        "next_run": run_at.isoformat(timespec="seconds"),
        "repeat_every_minutes": repeat_every_minutes,
        "enabled": True,
        "created": now_iso(),
        "last_run": None,
        "last_conversation": None,
    })
    return f"Scheduled task {t['id']} for {t['next_run']}" + (
        f", repeating every {repeat_every_minutes} min" if repeat_every_minutes else "")


@tool()
def list_tasks() -> str:
    """List scheduled tasks."""
    return json.dumps(tasks.all(), indent=2) or "[]"


@tool()
def cancel_task(task_id: str) -> str:
    """Cancel and delete a scheduled task.

    Args:
        task_id: The task id.
    """
    return "Cancelled." if tasks.remove(task_id) else "No task with that id."


# ───────────────────────────── system ─────────────────────────────

@tool()
def system_status() -> dict:
    """Report the computer's CPU, memory, disk, battery, uptime and top processes."""
    try:
        import psutil
    except ImportError:
        return {"error": "psutil not installed"}
    vm = psutil.virtual_memory()
    du = psutil.disk_usage(str(Path.home()))
    procs = sorted(
        (p.info for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"])),
        key=lambda i: i.get("memory_percent") or 0, reverse=True)[:8]
    batt = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    return {
        "os": f"{platform.system()} {platform.release()}",
        "cpu_percent": psutil.cpu_percent(interval=0.3),
        "cpu_count": psutil.cpu_count(),
        "memory": {"used_gb": round(vm.used / 1e9, 1), "total_gb": round(vm.total / 1e9, 1), "percent": vm.percent},
        "disk_home": {"free_gb": round(du.free / 1e9, 1), "total_gb": round(du.total / 1e9, 1), "percent": du.percent},
        "battery": {"percent": batt.percent, "plugged_in": batt.power_plugged} if batt else None,
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
        "top_processes_by_memory": procs,
    }


@tool()
def open_url(url: str) -> str:
    """Open a URL or local file in the user's default browser/app.

    Args:
        url: http(s) URL or file path.
    """
    if not re.match(r"^(https?|file)://", url):
        url = resolve(url).as_uri()
    ok = webbrowser.open(url)
    return "Opened." if ok else "Could not open a browser on this machine."


@tool()
def notify(title: str, message: str) -> str:
    """Show a desktop notification to the user (also shown in the dashboard).

    Args:
        title: Short title.
        message: Body text.
    """
    try:
        if sys.platform == "darwin":
            script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
            os.spawnlp(os.P_NOWAIT, "osascript", "osascript", "-e", script)
        elif shutil.which("notify-send"):
            os.spawnlp(os.P_NOWAIT, "notify-send", "notify-send", title, message)
    except OSError:
        pass
    return "Notification sent."


# ───────────────────────────── plugins ────────────────────────────

def load_plugins() -> list[str]:
    loaded = []
    for f in sorted(settings.plugins_dir.glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"jarvis_plugin_{f.stem}", f)
        if not spec or not spec.loader:
            continue
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
            loaded.append(f.name)
        except Exception as e:  # a broken plugin must not take Jarvis down
            print(f"[jarvis] plugin {f.name} failed to load: {e}")
    return loaded
