"""Runs scheduled tasks: each due task becomes a new conversation that Jarvis works through."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from .store import conversations, now_iso, tasks

# run(conv_id, prompt) -> awaitable; provided by the server so runs stream to the dashboard
Runner = Callable[[str, str], Awaitable[None]]


async def scheduler_loop(run: Runner, on_change: Callable[[], Awaitable[None]], interval: int = 20) -> None:
    while True:
        try:
            now = datetime.now().astimezone()
            for t in tasks.all():
                if not t.get("enabled", True):
                    continue
                try:
                    due = datetime.fromisoformat(t["next_run"])
                except (KeyError, ValueError):
                    continue
                if due.tzinfo is None:
                    due = due.astimezone()
                if due > now:
                    continue

                conv = conversations.create(title=f"⏰ {t['title']}", source="schedule")
                every = int(t.get("repeat_every_minutes") or 0)
                if every > 0:
                    nxt = due
                    while nxt <= now:  # skip runs missed while Jarvis was off
                        nxt += timedelta(minutes=every)
                    tasks.update(t["id"], next_run=nxt.isoformat(timespec="seconds"),
                                 last_run=now_iso(), last_conversation=conv["id"])
                else:
                    tasks.update(t["id"], enabled=False, last_run=now_iso(), last_conversation=conv["id"])
                await on_change()
                prompt = (f"(This is scheduled task '{t['title']}' firing now. Carry it out; if it is a "
                          f"reminder, use `notify` and keep the reply short.)\n\n{t['prompt']}")
                asyncio.create_task(run(conv["id"], prompt))
        except Exception as e:  # never let the scheduler die
            print(f"[jarvis] scheduler error: {e}")
        await asyncio.sleep(interval)
