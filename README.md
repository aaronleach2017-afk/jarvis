# J.A.R.V.I.S. — a personal agentic OS powered by Claude

Jarvis runs on your own computer. Claude is the brain, and a set of local tools let it
act on your machine. You talk to it through a HUD-style web dashboard, by typing or by voice.

## What it can do

| Capability | Tools |
|---|---|
| Run commands on your computer | `run_shell`: read-only commands (`ls`, `git status`, `df`…) run immediately; everything else waits for your approval |
| Work with files | `read_file`, `list_dir`, `write_file`, `edit_file` (writes and edits need approval) |
| Remember you across conversations | `remember`, `recall`, `forget`: stored in `~/.jarvis/memory.json` and shown in the dashboard |
| Act on its own schedule | `schedule_task`, `list_tasks`, `cancel_task`: "remind me in 20 minutes", "every weekday at 9am, check disk space" |
| Know the machine | `system_status`: CPU, RAM, disk, battery, top processes (also live gauges in the dashboard) |
| Reach you | `notify` (desktop and dashboard notification), `open_url` |
| Use the internet | Claude's built-in web search and web fetch |
| Your notes and sensors | `search_vault`, `edgex_readings` (read-only) |
| Grow | Plugins: drop a Python file in `~/.jarvis/plugins/` (see `plugins_example/weather.py`) |

## The dashboard

One screen, no tabs:

| Area | What it shows |
|---|---|
| Header | Clock, CPU/RAM/disk (and battery), the model, and voice: 🎙 to talk (Alt+V), 🔈 to have replies spoken |
| Skills | One button per skill. A button runs the skill at once, or asks you one question first |
| Today | Today's daily note from your vault as a checklist you can tick, plus what's scheduled today |
| Chat | The conversation with Jarvis; switch conversations from the drop-down |
| Terminals | Two shells. Each command runs to completion (no `vim`/`top`); `cd`, ↑/↓ history, Ctrl+C, Ctrl+L |
| Links | Your everyday sites (Planner, Outlook, …) one click away. ＋ adds one, ✎ removes. Saved in `~/.jarvis/links.json` on your computer, never in this repo, and Jarvis can open them by name |
| Live data | Your vault (note count, recently edited notes, which open in Obsidian) and EdgeX devices with their latest readings (amber = no reading for 15 min) |

### Skills

Skills live in `~/.jarvis/skills/`. Seven starters are written on first run: Morning brief, Plan my day, Capture,
Search vault, Sensor check, Machine health and End of day. Add your own as a Markdown file:

```markdown
---
name: Fridge log
icon: ❄
description: Log today's fridge temperatures to my vault.
input: Anything unusual? (optional)
---
Read the latest Temperature for every REFRIGERATOR-* and FREEZER-* device from EdgeX and append a table
to today's daily note under "## Fridge log". Notes from me: {input}
```

`{input}` is replaced by what you type when the button asks its question. A Claude-style skill folder
(`~/.jarvis/skills/<name>/SKILL.md`) works too. Reload the page to see new skills.

The dashboard streams Jarvis's thinking, each tool call and its output live. It also has
approve/deny prompts with an optional note, a list of conversations, scheduled tasks, memory,
push-to-talk voice input, and spoken replies (🔈 button; the browser's Web Speech API works best in Chrome).

## Run it

```bash
cd jarvis
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Sign in to Claude: run `ant auth login` (browser sign-in to a Claude Console account), **or**
`export ANTHROPIC_API_KEY=sk-ant-...`.

```bash
python -m jarvis
```

The dashboard opens at <http://127.0.0.1:8765>.

## Configure (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `JARVIS_MODEL` | `claude-opus-5-5` | Claude model |
| `JARVIS_EFFORT` | `medium` | `low`/`medium`/`high`/`xhigh`/`max`: how hard it thinks (cost vs. depth) |
| `JARVIS_USER_NAME` | — | What Jarvis calls you |
| `JARVIS_WORKDIR` | your home folder | Default folder for commands and relative paths |
| `JARVIS_HOME` | `~/.jarvis` | Where conversations, memory, tasks and plugins live |
| `JARVIS_AUTO_APPROVE` | `0` | `1` skips every approval prompt. **Only do this if you fully trust it.** |
| `JARVIS_WEB` | `1` | Web search/fetch on or off |
| `JARVIS_PORT` | `8765` | Dashboard port |
| `JARVIS_VAULT` | — | Your Obsidian vault, or any folder of Markdown notes |
| `JARVIS_DAILY_DIR` / `JARVIS_DAILY_FORMAT` | from Obsidian's Daily Notes settings | Daily-note folder (relative to the vault) and file name, e.g. `Journal` and `%Y-%m-%d` |
| `JARVIS_EDGEX` | `1` | Show EdgeX data when it answers; `0` hides it |
| `JARVIS_EDGEX_DATA_URL` | `http://localhost:59880` | EdgeX core-data |
| `JARVIS_EDGEX_METADATA_URL` | `http://localhost:59881` | EdgeX core-metadata |
| `JARVIS_EDGEX_TOKEN` | — | JWT, if your EdgeX has security turned on |
| `JARVIS_TERMINALS` | `1` on localhost | Dashboard terminals. Off by default if Jarvis listens beyond your machine, since they run anything typed |

## Write a plugin

```python
# ~/.jarvis/plugins/spotify.py
from jarvis.tools import tool

@tool(needs_approval=False)
def now_playing() -> str:
    """Return the song currently playing."""
    ...
```

The type hints become the input schema, and the docstring tells Claude what the tool does.
Restart Jarvis to load new plugins.

## How it works

```
browser dashboard ──WebSocket──▶ server.py (FastAPI, localhost only)
                                    │  hub: broadcasts events, collects approvals
                                    ▼
                                 agent.py ── streaming tool-use loop ──▶ Claude API
                                    │            (adaptive thinking, prompt caching,
                                    │             compaction, refusal fallbacks)
                                    ▼
                                 tools.py  (shell, files, memory, scheduler, system, plugins)
                                 scheduler.py → fires due tasks as new conversations
                                 store.py → JSON files in ~/.jarvis
```

- Each conversation's system prompt is frozen when the conversation starts (with your memories
  as they were then), so prompt caching keeps longer chats cheap.
- Every response block, including thinking, is stored and sent back unchanged.
- Long chats are compacted on Claude's side automatically.
- If the API rejects an optional feature (fallbacks, compaction, web tools), Jarvis logs it and
  continues without that feature.
- Stopping a run in the middle closes off any unanswered tool calls, so the conversation can continue.

## Safety notes

- The server listens on `127.0.0.1` only, and refuses foreign `Host` and `Origin` headers, so
  other websites can't drive it.
- When nobody has the dashboard open, scheduled tasks can't get approvals. Any action that needs
  approval is declined, and Jarvis is told why.
- Jarvis can read any file your user account can read, and the contents of what it reads are sent
  to Claude. Keep that in mind with secrets.
