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
| Grow | Plugins: drop a Python file in `~/.jarvis/plugins/` (see `plugins_example/weather.py`) |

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
