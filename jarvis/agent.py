"""The Jarvis brain: a streaming Claude tool-use loop with approvals, memory and persistence."""

from __future__ import annotations

import asyncio
import json
import platform
from datetime import datetime
from typing import Any, Awaitable, Callable

import anthropic

from . import dashboard
from . import tools as toolmod
from .config import settings
from .store import conversations, memory

Emit = Callable[[dict], Awaitable[None]]
# Returns (approved, optional note from the user)
Approver = Callable[[str, str, dict], Awaitable[tuple[bool, str]]]

TIME_PREFIX = "[Local time: "

BASE_SYSTEM = """You are Jarvis, a personal AI operating system running on the user's own computer.
You are calm, capable and concise, with a light touch of dry wit. You act; you don't just advise.

## How you work
- You have real tools on the user's machine: a shell, files, long-term memory, a task scheduler,
  system status, notifications, a browser opener, and (when enabled) web search and web fetch.
- Prefer doing the task over describing how to do it. Chain tools as needed, check your results,
  and report what you actually did and what you found. If something failed, say so plainly.
- Shell commands that change things, and every file write or edit, wait for the user's approval in the
  dashboard. If they decline, don't retry the same action; ask what they'd like instead.
  Never try to get around the approval step, e.g. by writing a script that does the declined thing.
- Before destructive or hard-to-undo actions (deleting files, killing processes, sending anything
  to other people), state what you will do in one line first.
- Use `remember` when you learn a durable fact about the user (preferences, people, projects,
  routines). Don't store secrets such as passwords or keys. Use `recall` when past context may help.
- Use `schedule_task` for reminders and recurring jobs ("every morning", "in 20 minutes").
  The prompt you schedule runs later with no chat history, so make it self-contained.
- Each user message starts with the current local time; use it for anything time-relative.
- Format replies in short Markdown. Keep them brief unless asked for detail.
"""


def build_context_snapshot() -> str:
    mems = memory.all()[-60:]
    mem_text = "\n".join(f"- ({m['id']}) {m['text']}" for m in mems) or "- (none yet)"
    user = f"The user's name is {settings.user_name}.\n" if settings.user_name else ""
    plugins = ", ".join(sorted(toolmod.REGISTRY)) or "none"
    return (
        f"## Environment\n{user}"
        f"OS: {platform.system()} {platform.release()} ({platform.machine()})\n"
        f"Working directory: {settings.workdir}\n"
        f"Approval mode: {'auto-approve everything' if settings.auto_approve else 'ask for changes'}\n"
        f"Local tools: {plugins}\n\n"
        f"## What you remember about the user (snapshot at conversation start)\n{mem_text}\n"
        f"{dashboard.context_section()}"
    )


def _repair_dangling_tool_calls(messages: list[dict]) -> None:
    """If a run was interrupted after Claude asked for tools, answer those calls so history stays valid."""
    if not messages or messages[-1]["role"] != "assistant":
        return
    pending = [b for b in messages[-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
    if pending:
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b["id"], "is_error": True,
             "content": "Interrupted by the user before this ran."} for b in pending
        ]})


class Jarvis:
    def __init__(self) -> None:
        self.client = anthropic.AsyncAnthropic()
        self.features = {
            "fallbacks": settings.use_fallbacks,
            "compaction": settings.use_compaction,
            "web": settings.use_web,
            "eager": True,
        }

    # ── request building ──────────────────────────────────────────

    def _tool_defs(self) -> list[dict]:
        defs = []
        for t in sorted(toolmod.REGISTRY.values(), key=lambda t: t.name):  # stable order → cacheable
            d = t.api_definition()
            if not self.features["eager"]:
                d.pop("eager_input_streaming", None)
            defs.append(d)
        if self.features["web"]:
            defs.append({"type": "web_search_20260209", "name": "web_search", "max_uses": 5})
            defs.append({"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 5})
        return defs

    def _params(self, conv: dict) -> dict:
        params: dict[str, Any] = {
            "model": settings.model,
            "max_tokens": settings.max_tokens,
            "system": [{"type": "text", "text": BASE_SYSTEM + "\n" + conv["context_snapshot"],
                        "cache_control": {"type": "ephemeral"}}],
            "cache_control": {"type": "ephemeral"},  # also cache the growing conversation
            "messages": conv["messages"],
            "tools": self._tool_defs(),
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": settings.effort},
        }
        betas = []
        if self.features["fallbacks"]:
            betas.append("server-side-fallback-2026-07-01")
            params["fallbacks"] = "default"
        if self.features["compaction"]:
            betas.append("compact-2026-01-12")
            params["context_management"] = {"edits": [{"type": "compact_20260112"}]}
        if betas:
            params["betas"] = betas
        return params

    def _drop_rejected_feature(self, err: anthropic.BadRequestError) -> bool:
        msg = str(err.message).lower()
        for feature, keys in (
            ("fallbacks", ("fallback",)),
            ("compaction", ("context_management", "compact")),
            ("eager", ("eager_input_streaming",)),
            ("web", ("web_search", "web_fetch")),
        ):
            if self.features[feature] and any(k in msg for k in keys):
                self.features[feature] = False
                print(f"[jarvis] API rejected '{feature}', continuing without it: {err.message}")
                return True
        return False

    # ── one model call, streamed to the UI ────────────────────────

    async def _stream_once(self, conv: dict, emit: Emit):
        while True:
            try:
                async with self.client.beta.messages.stream(**self._params(conv)) as stream:
                    async for event in stream:
                        await self._forward(event, emit)
                    return await stream.get_final_message()
            except anthropic.BadRequestError as e:
                if not self._drop_rejected_feature(e):
                    raise

    async def _forward(self, event: Any, emit: Emit) -> None:
        et = event.type
        if et == "text":
            await emit({"type": "text", "delta": event.text})
        elif et == "thinking" and event.thinking:
            await emit({"type": "thinking", "delta": event.thinking})
        elif et == "content_block_start":
            b = event.content_block
            if b.type == "tool_use":
                await emit({"type": "tool_pending", "id": b.id, "name": b.name})
            elif b.type == "text":
                await emit({"type": "text_start"})
        elif et == "content_block_stop":
            b = event.content_block
            if b.type == "server_tool_use":
                await emit({"type": "server_tool", "id": b.id, "name": b.name, "input": b.input})
            elif b.type in ("web_search_tool_result", "web_fetch_tool_result"):
                await emit({"type": "server_tool_result", "id": b.tool_use_id,
                            "summary": _summarize_server_result(b)})
            elif b.type == "compaction":
                await emit({"type": "info", "text": "Older context was compacted to save space."})
            elif b.type == "fallback":
                await emit({"type": "info", "text": "Answered by a fallback model."})

    # ── the agent loop ────────────────────────────────────────────

    async def run_turn(self, conv_id: str, user_text: str, emit: Emit, approve: Approver) -> None:
        conv = conversations.get(conv_id)
        if conv is None:
            raise ValueError(f"No conversation {conv_id}")
        if conv["context_snapshot"] is None:
            conv["context_snapshot"] = build_context_snapshot()
        if not conv["messages"] and conv["title"] in ("New conversation", ""):
            conv["title"] = user_text.strip().splitlines()[0][:60] or "Conversation"

        messages: list[dict] = conv["messages"]
        _repair_dangling_tool_calls(messages)
        stamp = datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z")
        messages.append({"role": "user", "content": [
            {"type": "text", "text": f"{TIME_PREFIX}{stamp}]"},
            {"type": "text", "text": user_text},
        ]})
        conversations.save(conv)
        await emit({"type": "turn_start", "title": conv["title"]})

        json_retries = 0
        try:
            for _ in range(settings.max_steps):
                try:
                    response = await self._stream_once(conv, emit)
                    json_retries = 0
                except ValueError:
                    # Tool input JSON the SDK could not parse at all: re-issue the turn.
                    json_retries += 1
                    if json_retries > 2:
                        raise
                    await emit({"type": "info", "text": "Retrying a garbled tool call…"})
                    continue

                # Keep every block unchanged (thinking, compaction, fallback) - the API needs them back.
                messages.append({"role": "assistant",
                                 "content": [b.to_dict() for b in response.content]})
                conversations.save(conv)
                await emit({"type": "usage", "usage": _usage(response)})

                if response.stop_reason == "pause_turn":
                    continue
                if response.stop_reason == "refusal":
                    await emit({"type": "error", "text": "Claude declined this request."})
                    break

                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if not tool_uses:
                    break

                results = []
                for tu in tool_uses:
                    results.append(await self._run_tool(conv_id, tu, response.stop_reason, emit, approve))
                messages.append({"role": "user", "content": results})
                conversations.save(conv)
            else:
                await emit({"type": "info", "text": f"Stopped after {settings.max_steps} steps."})
        except asyncio.CancelledError:
            _repair_dangling_tool_calls(messages)
            conversations.save(conv)
            await emit({"type": "info", "text": "Stopped."})
            raise
        finally:
            await emit({"type": "turn_end"})

    async def _run_tool(self, conv_id: str, tu: Any, stop_reason: str, emit: Emit,
                        approve: Approver) -> dict:
        def result(text: str, error: bool = False) -> dict:
            return {"type": "tool_result", "tool_use_id": tu.id, "content": text, "is_error": error}

        t = toolmod.REGISTRY.get(tu.name)
        args = tu.input
        await emit({"type": "tool_call", "id": tu.id, "name": tu.name, "input": args})

        if stop_reason == "max_tokens":
            out = result("Your output hit the length limit and this tool input was cut off. "
                         "Retry with a smaller input (e.g. split the file into parts).", True)
        elif t is None:
            out = result(f"Unknown tool '{tu.name}'.", True)
        elif (problem := toolmod.validate_input(t, args)) is not None:
            out = result(json.dumps({"INVALID_INPUT": problem, "received": args}, default=str), True)
        else:
            approved, note = True, ""
            if t.requires_approval(args):
                await emit({"type": "tool_status", "id": tu.id, "status": "awaiting approval"})
                approved, note = await approve(conv_id, tu.name, args)
            if not approved:
                msg = "The user declined this action."
                out = result(msg + (f" Their note: {note}" if note else ""), True)
            else:
                await emit({"type": "tool_status", "id": tu.id, "status": "running"})
                try:
                    out = result(await t.run(args))
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # report tool failures to Claude instead of crashing
                    out = result(f"{type(e).__name__}: {e}", True)

        await emit({"type": "tool_result", "id": tu.id, "is_error": out["is_error"],
                    "output": out["content"][:4000]})
        return out


def _usage(resp: Any) -> dict:
    u = resp.usage
    return {k: getattr(u, k, None) for k in
            ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}


def _summarize_server_result(block: Any) -> str:
    c = block.content
    if isinstance(c, list):  # web search success: list of results
        return "\n".join(f"• {getattr(r, 'title', '')} — {getattr(r, 'url', '')}" for r in c[:6])
    err = getattr(c, "error_code", None)
    if err:
        return f"error: {err}"
    url = getattr(c, "url", "")
    return f"fetched {url}" if url else "done"


def history_for_display(conv: dict) -> list[dict]:
    """Flatten stored API messages into simple items the dashboard can render."""
    items: list[dict] = []
    tool_index: dict[str, dict] = {}
    for msg in conv["messages"]:
        content = msg["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if msg["role"] == "user":
            texts = [b["text"] for b in content
                     if b.get("type") == "text" and not b["text"].startswith(TIME_PREFIX)]
            if texts:
                items.append({"kind": "user", "text": "\n".join(texts)})
            for b in content:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in tool_index:
                    out = b.get("content")
                    if isinstance(out, list):
                        out = "\n".join(x.get("text", "") for x in out if isinstance(x, dict))
                    tool_index[b["tool_use_id"]].update(output=str(out)[:4000], is_error=b.get("is_error", False))
        else:
            for b in content:
                t = b.get("type")
                if t == "text" and b.get("text"):
                    items.append({"kind": "assistant", "text": b["text"]})
                elif t == "thinking" and b.get("thinking"):
                    items.append({"kind": "thinking", "text": b["thinking"]})
                elif t in ("tool_use", "server_tool_use"):
                    item = {"kind": "tool", "id": b["id"], "name": b["name"], "input": b.get("input"),
                            "output": None, "is_error": False, "server": t == "server_tool_use"}
                    tool_index[b["id"]] = item
                    items.append(item)
    return items
