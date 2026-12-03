"""What the one-screen dashboard shows besides the chat: skills, today's plan, the notes vault,
EdgeX sensor data and the terminals. Also gives Jarvis read-only tools for the vault and EdgeX."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import settings
from .store import links, tasks
from .tools import tool

Emit = Callable[[dict], Awaitable[None]]


def _frontmatter(text: str) -> tuple[dict, str]:
    """Split simple `key: value` YAML frontmatter from a Markdown body."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            meta[m[1].lower()] = m[2].strip().strip("\"'")
    return meta, text[end + 4:].lstrip("\n")


# ───────────────────────────── skills ─────────────────────────────
# A skill is a button that starts Jarvis on a saved job. Two kinds live in ~/.jarvis/skills/:
#   name.md          frontmatter (name, description, icon, input) + the prompt. {input} is replaced
#                    by what you type when the skill has an `input` question.
#   name/SKILL.md    a Claude-style skill folder; Jarvis is told to follow its instructions.

DEFAULT_SKILLS = {
    "morning-brief.md": """---
name: Morning brief
icon: ☀
description: Today's plan, schedule, sensor alerts and machine health in one short list.
---
Give me my morning brief. Read today's daily note from my vault if there is one, list what I have scheduled today,
check EdgeX for sensor readings that look stale or out of range (if EdgeX is connected), and check my machine's health.
Keep it to a short list, most urgent first.
""",
    "plan-my-day.md": """---
name: Plan my day
icon: ◎
description: Turn today's note, yesterday's leftovers and the schedule into a checklist.
input: Anything specific today? (optional)
---
Help me plan today. Read today's daily note and yesterday's (for unfinished checkboxes), and my scheduled tasks.
Propose a short plan as a Markdown checklist. Once I agree, add it to today's daily note under "## Plan"
(create the note if it doesn't exist; ask before writing).

What I said about today: {input}
""",
    "capture.md": """---
name: Capture
icon: ✎
description: Add a thought or task to today's daily note.
input: What should I capture?
---
Append this to today's daily note under "## Notes" with the current time (create the note or the section if needed).
If it is a task, write it as a checkbox. Text: {input}
""",
    "search-vault.md": """---
name: Search vault
icon: ⌕
description: Find what my notes say about something.
input: What are you looking for?
---
Search my vault for notes about the following, read the most relevant ones, and summarise what I have,
naming the notes: {input}
""",
    "sensor-check.md": """---
name: Sensor check
icon: ⌁
description: EdgeX devices: stale, erroring or out-of-range readings.
---
Check every EdgeX device's latest readings. Flag anything with no reading in the last 15 minutes, anything out of a
sensible range for what it measures, and any device that is disabled or down. Reply with a short table
(device, reading, value, age) of the problems only, then one line saying how many are fine.
""",
    "machine-health.md": """---
name: Machine health
icon: ⚙
description: Disk, memory, CPU and runaway processes.
---
Check my computer's health: disk space, memory, CPU and the heaviest processes. Tell me only what needs attention
and what you'd do about it.
""",
    "end-of-day.md": """---
name: End of day
icon: ☾
description: What got done, and carry the rest to tomorrow.
---
Review today's daily note: what got done and what didn't. Offer to copy unfinished checkboxes into tomorrow's note
(ask before writing). Finish with a three-line summary of my day.
""",
}


def seed_skills() -> None:
    """Write the starter skills once, on first run. Deleting them later doesn't bring them back."""
    marker = settings.skills_dir / ".seeded"
    if marker.exists():
        return
    if not any(settings.skills_dir.iterdir()):
        for name, text in DEFAULT_SKILLS.items():
            (settings.skills_dir / name).write_text(text)
    marker.write_text(datetime.now().isoformat())


def _pretty(name: str) -> str:
    """'equipment-manual-finder' -> 'Equipment manual finder'; real names are left alone."""
    if " " not in name and re.search(r"[-_]", name):
        name = re.sub(r"[-_]+", " ", name).strip().capitalize()
    return name


def load_skills() -> list[dict]:
    out = []
    root = settings.skills_dir
    for f in sorted(root.glob("*.md")) + sorted(root.glob("*/SKILL.md")):
        try:
            meta, body = _frontmatter(f.read_text(errors="replace"))
        except OSError:
            continue
        folder = f.name == "SKILL.md"
        sid = f.parent.name if folder else f.stem
        out.append({
            "id": sid,
            "name": _pretty(meta.get("name") or sid),
            "description": meta.get("description", ""),
            "icon": meta.get("icon") or ("◆" if folder else "▸"),
            # Claude-style skills usually need to know what to work on, so they always offer a box.
            "input": meta.get("input") or ("What should it work on? (optional)" if folder else ""),
            "kind": "folder" if folder else "prompt",
            "path": str(f),
            "body": body,
        })
    return out


def public_skills() -> list[dict]:
    return [{k: s[k] for k in ("id", "name", "description", "icon", "input", "kind")} for s in load_skills()]


def skill_prompt(skill_id: str, user_input: str) -> str | None:
    skill = next((s for s in load_skills() if s["id"] == skill_id), None)
    if not skill:
        return None
    user_input = user_input.strip()
    if skill["kind"] == "folder":
        text = (f"Skill: {skill['name']}\n\nUse my '{skill['name']}' skill. Its instructions are below; follow them. "
                f"Files it refers to are relative to {Path(skill['path']).parent}.\n\n<skill>\n{skill['body']}\n</skill>")
        return text + (f"\n\nMy request: {user_input}" if user_input else "")
    body = skill["body"].strip()
    if "{input}" in body:
        body = body.replace("{input}", user_input or "(nothing specific)")
    elif user_input:
        body += f"\n\nDetails from me: {user_input}"
    return f"Skill: {skill['name']}\n\n{body}"


# ───────────────────────────── links ──────────────────────────────

_KNOWN_SITES = {"planner.cloud.microsoft": "Planner", "tasks.office.com": "Planner",
                "outlook.cloud.microsoft": "Outlook", "outlook.office.com": "Outlook",
                "outlook.live.com": "Outlook", "teams.microsoft.com": "Teams",
                "claude.ai": "Claude", "github.com": "GitHub"}


def _default_link_name(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or url).lower().removeprefix("www.")
    if host in _KNOWN_SITES:
        return _KNOWN_SITES[host]
    parts = host.split(".")
    main = parts[-2] if len(parts) >= 2 else parts[0]
    if main in ("cloud", "office", "microsoft", "google", "io", "com") and len(parts) >= 3:
        main = parts[-3]
    if parts[0] not in ("app", "apps", "dashboard", "web", main) and len(parts) > 2:
        return f"{main.capitalize()} {parts[0]}"
    return main.capitalize()


def list_links() -> list[dict]:
    return links.all()


def add_link(url: str, name: str = "") -> dict:
    url = url.strip()
    if not re.match(r"^https?://[^\s/]+", url):
        raise ValueError("A link must start with http:// or https://")
    if len(url) > 4000:
        raise ValueError("That link is too long.")
    name = (name.strip() or _default_link_name(url))[:60]
    return links.add({"name": name, "url": url})


def remove_link(link_id: str) -> bool:
    return links.remove(link_id)


# ───────────────────────────── vault ──────────────────────────────

_MOMENT = [("YYYY", "%Y"), ("YY", "%y"), ("MMMM", "%B"), ("MMM", "%b"), ("MM", "%m"),
           ("dddd", "%A"), ("ddd", "%a"), ("DD", "%d")]


def _moment_to_strftime(fmt: str) -> str:
    out, i = "", 0
    while i < len(fmt):
        for tok, rep in _MOMENT:
            if fmt.startswith(tok, i):
                out += rep
                i += len(tok)
                break
        else:
            out += fmt[i]
            i += 1
    return out


def vault_root() -> Path | None:
    v = settings.vault
    return v.resolve() if v and v.is_dir() else None


def _daily_settings(root: Path) -> tuple[list[str], str]:
    """Folders to look in and the file-name format for daily notes."""
    folder, fmt = settings.daily_dir, settings.daily_format
    cfg = root / ".obsidian" / "daily-notes.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text())
            folder = folder or data.get("folder", "")
            if not fmt and data.get("format"):
                fmt = _moment_to_strftime(data["format"])
        except (OSError, json.JSONDecodeError):
            pass
    folders = [folder] if folder else ["Daily", "Daily Notes", "Journal", "Journal/Daily", "Calendar", ""]
    return folders, fmt or "%Y-%m-%d"


def daily_note_path(day: date) -> Path | None:
    root = vault_root()
    if not root:
        return None
    folders, fmt = _daily_settings(root)
    name = day.strftime(fmt) + ".md"
    for folder in folders:
        p = (root / folder / name)
        if p.is_file():
            return p
    for folder in folders:  # not written yet: where it would go
        if (root / folder).is_dir():
            return root / folder / name
    return root / name


_CHECK = re.compile(r"^(\s*)[-*+] \[( |x|X)\] (.*)$")


def _note_items(path: Path) -> tuple[list[dict], list[str]]:
    items, preview = [], []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return items, preview
    in_front = bool(lines and lines[0].strip() == "---")
    for n, line in enumerate(lines, start=1):
        if in_front:
            if n > 1 and line.strip() == "---":
                in_front = False
            continue
        m = _CHECK.match(line)
        if m:
            items.append({"line": n, "text": m[3], "done": m[2] != " ", "indent": len(m[1].expandtabs(2)) // 2})
        elif line.strip() and len(preview) < 14:
            preview.append(line.rstrip())
    return items, preview


def today() -> dict:
    now = datetime.now().astimezone()
    d = now.date()
    root = vault_root()
    note: dict[str, Any] = {"configured": bool(settings.vault), "found": bool(root)}
    if root:
        p = daily_note_path(d)
        note["rel"] = str(p.relative_to(root)) if p else None
        note["exists"] = bool(p and p.is_file())
        if note["exists"]:
            note["items"], note["preview"] = _note_items(p)
            note["link"] = _obsidian_link(root, p)
    sched = []
    end_of_day = datetime.combine(d + timedelta(days=1), datetime.min.time()).astimezone()
    for t in tasks.all():
        try:
            nxt = datetime.fromisoformat(t["next_run"])
        except (KeyError, ValueError):
            continue
        nxt = nxt if nxt.tzinfo else nxt.astimezone()
        ran_today = (t.get("last_run") or "")[:10] == d.isoformat()
        due_today = t.get("enabled", True) and nxt < end_of_day
        if due_today or ran_today:
            sched.append({"id": t["id"], "title": t["title"], "at": nxt.isoformat() if due_today else None,
                          "done": not due_today, "repeat": int(t.get("repeat_every_minutes") or 0),
                          "conversation": t.get("last_conversation")})
    sched.sort(key=lambda s: (s["done"], s["at"] or ""))
    return {"date": d.isoformat(), "note": note, "schedule": sched}


def toggle_item(line: int, text: str, done: bool) -> dict:
    p = daily_note_path(date.today())
    if not p or not p.is_file():
        raise ValueError("Today's note doesn't exist.")
    lines = p.read_text(errors="replace").splitlines(keepends=True)
    if not (1 <= line <= len(lines)):
        raise ValueError("The note changed. Refresh and try again.")
    m = _CHECK.match(lines[line - 1].rstrip("\r\n"))
    if not m or m[3] != text:
        raise ValueError("The note changed. Refresh and try again.")
    old = lines[line - 1]
    i = old.index("[") + 1
    lines[line - 1] = old[:i] + ("x" if done else " ") + old[i + 1:]
    p.write_text("".join(lines))
    return today()


def _obsidian_link(root: Path, p: Path) -> str:
    rel = str(p.relative_to(root))[:-3] if p.suffix == ".md" else str(p.relative_to(root))
    return "obsidian://open?" + urllib.parse.urlencode({"vault": root.name, "file": rel}, quote_via=urllib.parse.quote)


def _md_files(root: Path, limit: int = 20000):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules",)]
        for f in filenames:
            if f.endswith(".md"):
                yield Path(dirpath) / f
                n += 1
                if n >= limit:
                    return


_vault_cache: dict[str, Any] = {"at": 0.0, "data": None}


def vault_overview() -> dict:
    if not settings.vault:
        return {"configured": False}
    root = vault_root()
    if not root:
        return {"configured": True, "found": False, "path": str(settings.vault)}
    if time.time() - _vault_cache["at"] < 20 and _vault_cache["data"]:
        return _vault_cache["data"]
    files = []
    for f in _md_files(root):
        try:
            files.append((f.stat().st_mtime, f))
        except OSError:
            pass
    files.sort(reverse=True)
    today_start = datetime.combine(date.today(), datetime.min.time()).timestamp()
    data = {
        "configured": True, "found": True, "name": root.name, "path": str(root),
        "notes": len(files),
        "edited_today": sum(1 for m, _ in files if m >= today_start),
        "recent": [{"name": f.stem, "rel": str(f.relative_to(root)), "modified": m,
                    "link": _obsidian_link(root, f)} for m, f in files[:7]],
    }
    _vault_cache.update(at=time.time(), data=data)
    return data


# ───────────────────────────── EdgeX ──────────────────────────────

_edgex_state: dict[str, Any] = {"at": 0.0, "data": None, "down_until": 0.0, "version": None}


def _get_json(url: str, timeout: float = 2.0) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if settings.edgex_token:
        req.add_header("Authorization", f"Bearer {settings.edgex_token}")
    with urllib.request.urlopen(req, timeout=timeout) as r:  # local service; URL comes from settings
        return json.loads(r.read().decode() or "{}")


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def edgex_snapshot(force: bool = False) -> dict:
    if not settings.edgex:
        return {"enabled": False}
    st = _edgex_state
    now = time.time()
    if not force and st["data"] and now - st["at"] < 5:
        return st["data"]
    if not force and now < st["down_until"] and st["data"]:
        return st["data"]
    base, meta = settings.edgex_data_url.rstrip("/"), settings.edgex_metadata_url.rstrip("/")
    try:
        version = st["version"]
        if not version:
            for v in ("v3", "v2"):
                try:
                    _get_json(f"{base}/api/{v}/ping", 1.5)
                    version = v
                    break
                except urllib.error.HTTPError:
                    continue
            if not version:
                raise ConnectionError("core-data didn't answer /api/v3/ping or /api/v2/ping")
            st["version"] = version
        readings = _get_json(f"{base}/api/{version}/reading/all?limit=300").get("readings") or []
        devices: dict[str, dict] = {}
        try:
            for d in _get_json(f"{meta}/api/{version}/device/all?limit=200").get("devices") or []:
                devices[d["name"]] = {"name": d["name"], "up": d.get("operatingState", "UP") == "UP",
                                      "enabled": d.get("adminState", "UNLOCKED") == "UNLOCKED",
                                      "profile": d.get("profileName", ""), "readings": {}}
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass  # metadata is optional: devices are then taken from the readings
        for r in readings:  # newest first; keep the latest per device + resource
            dev = devices.setdefault(r.get("deviceName", "?"), {"name": r.get("deviceName", "?"), "up": True,
                                                               "enabled": True, "profile": r.get("profileName", ""),
                                                               "readings": {}})
            res = r.get("resourceName", "?")
            origin = r.get("origin") or 0
            if res in dev["readings"] and dev["readings"][res]["origin"] >= origin:
                continue
            value = r.get("value")
            if value is None and r.get("binaryValue"):
                value = "(binary)"
            dev["readings"][res] = {"resource": res, "value": value, "number": _num(value),
                                    "units": r.get("units", ""), "origin": origin,
                                    "age_s": max(0, round(now - origin / 1e9)) if origin else None}
        devs = []
        for d in devices.values():
            d["readings"] = sorted(d["readings"].values(), key=lambda x: x["resource"])
            for x in d["readings"]:
                x.pop("origin", None)
            devs.append(d)
        devs.sort(key=lambda d: (not d["readings"], d["name"].lower()))
        data = {"enabled": True, "available": True, "version": version, "url": base, "devices": devs,
                "checked": now}
        st["down_until"] = 0.0
    except Exception as e:  # EdgeX is optional: report it as offline, don't break the dashboard
        st["version"] = None
        st["down_until"] = now + 30
        data = {"enabled": True, "available": False, "url": base,
                "error": f"{type(e).__name__}: {getattr(e, 'reason', e)}", "checked": now}
    st.update(at=now, data=data)
    return data


# ───────────────────────── tools for Jarvis ───────────────────────

@tool()
def edgex_readings(device: str = "") -> dict:
    """Latest sensor readings from the user's EdgeX Foundry instance (core-data and core-metadata),
    newest value per device and resource, with units and age in seconds. Read-only.

    Args:
        device: Only this device (case-insensitive substring); empty for all devices.
    """
    snap = edgex_snapshot(force=True)
    if not snap.get("available"):
        return {"available": False, "error": snap.get("error", "EdgeX is turned off (JARVIS_EDGEX=0)")}
    devs = [d for d in snap["devices"] if device.lower() in d["name"].lower()]
    return {"available": True, "api": snap["version"], "devices": devs}


@tool()
def search_vault(query: str, limit: int = 30) -> str:
    """Search the user's notes vault (Markdown files) for a word or phrase, case-insensitive.
    Returns matching lines as path:line: text. Use read_file on a hit to read the whole note.

    Args:
        query: Text to look for.
        limit: Maximum number of matching lines.
    """
    root = vault_root()
    if not root:
        return "No vault is set up (JARVIS_VAULT)."
    q = query.lower().strip()
    if not q:
        return "Give a word or phrase to search for."
    hits = []
    for f in _md_files(root):
        rel = f.relative_to(root)
        if q in str(rel).lower():
            hits.append(f"{rel}: (file name matches)")
        try:
            for n, line in enumerate(f.read_text(errors="replace").splitlines(), start=1):
                if q in line.lower():
                    hits.append(f"{rel}:{n}: {line.strip()[:200]}")
                    if len(hits) >= limit:
                        break
        except OSError:
            continue
        if len(hits) >= limit:
            break
    return f"Vault: {root}\n" + ("\n".join(hits) if hits else "No matches.")


def context_section() -> str:
    """Extra system-prompt context about the dashboard's data sources."""
    parts = []
    root = vault_root()
    if root:
        p = daily_note_path(date.today())
        parts.append(f"Notes vault: {root} (Markdown). Today's daily note: {p}"
                     f"{'' if p and p.is_file() else ' (not created yet)'}. Daily notes are named "
                     f"{_daily_settings(root)[1]}.md. Use search_vault to find notes.")
    if settings.edgex:
        parts.append(f"EdgeX Foundry: core-data at {settings.edgex_data_url}; use edgex_readings for sensor data.")
    saved = list_links()
    if saved:
        parts.append("The user's saved links (open them with open_url when asked, e.g. \"open my planner\"): "
                     + "; ".join(f"{l['name']}: {l['url']}" for l in saved))
    skills = load_skills()
    if skills:
        parts.append(f"The user's skills (dashboard buttons, files in {settings.skills_dir}): "
                     + "; ".join(f"{s['name']} ({s['description']})" for s in skills)
                     + ". If the user asks for one by name, read its file and follow it.")
    return ("## Data sources\n" + "\n".join(f"- {p}" for p in parts) + "\n") if parts else ""


# ───────────────────────────── terminals ──────────────────────────

TERMINAL_IDS = ("t1", "t2")
MAX_TERM_OUTPUT = 1_000_000


class Terminals:
    """Two simple shells for the dashboard. Each command runs to completion (no interactive programs)."""

    def __init__(self) -> None:
        self.cwd = {t: settings.workdir for t in TERMINAL_IDS}
        self.procs: dict[str, asyncio.subprocess.Process] = {}

    def state(self) -> dict:
        return {"enabled": bool(settings.terminals),
                "terms": {t: {"cwd": str(self.cwd[t]), "running": t in self.procs} for t in TERMINAL_IDS}}

    async def run(self, term: str, command: str, emit: Emit) -> None:
        if term not in self.cwd:
            return
        if term in self.procs:
            await emit({"type": "term_output", "term": term, "data": "A command is still running. Ctrl+C stops it.\n"})
            return
        command = command.strip()
        m = re.fullmatch(r"cd(?:\s+(.+))?", command)
        if m:
            target = (m[1] or "~").strip().strip("\"'")
            p = Path(os.path.expandvars(target)).expanduser()
            p = (self.cwd[term] / p if not p.is_absolute() else p).resolve()
            if p.is_dir():
                self.cwd[term] = p
                await emit({"type": "term_exit", "term": term, "code": 0, "cwd": str(p)})
            else:
                await emit({"type": "term_output", "term": term, "data": f"cd: no such directory: {target}\n"})
                await emit({"type": "term_exit", "term": term, "code": 1, "cwd": str(self.cwd[term])})
            return
        env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "PYTHONUNBUFFERED": "1", "PAGER": "cat",
               "GIT_PAGER": "cat"}
        kwargs: dict[str, Any] = {"start_new_session": True} if os.name == "posix" else {}
        try:
            proc = await asyncio.create_subprocess_shell(
                command, cwd=str(self.cwd[term]), env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)
        except OSError as e:
            await emit({"type": "term_output", "term": term, "data": f"{e}\n"})
            await emit({"type": "term_exit", "term": term, "code": 1, "cwd": str(self.cwd[term])})
            return
        self.procs[term] = proc
        await emit({"type": "term_start", "term": term})
        sent = 0
        try:
            while chunk := await proc.stdout.read(4096):
                if sent < MAX_TERM_OUTPUT:
                    sent += len(chunk)
                    data = chunk.decode(errors="replace")
                    if sent >= MAX_TERM_OUTPUT:
                        data += "\n[output limit reached; the command keeps running, Ctrl+C stops it]\n"
                    await emit({"type": "term_output", "term": term, "data": data})
            code = await proc.wait()
        finally:
            self.procs.pop(term, None)
        await emit({"type": "term_exit", "term": term, "code": code, "cwd": str(self.cwd[term])})

    async def interrupt(self, term: str) -> None:
        proc = self.procs.get(term)
        if not proc or proc.returncode is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGINT)
            else:
                proc.terminate()
        except ProcessLookupError:
            return
        await asyncio.sleep(2)
        if proc.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass


terminals = Terminals()
seed_skills()

if not settings.edgex:
    from . import tools as _tools
    _tools.REGISTRY.pop("edgex_readings", None)
