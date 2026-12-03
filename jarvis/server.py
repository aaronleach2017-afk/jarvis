"""Web dashboard + WebSocket API for Jarvis."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from . import dashboard
from . import tools as toolmod
from .agent import Jarvis, history_for_display
from .config import settings
from .scheduler import scheduler_loop
from .store import conversations, memory, tasks

STATIC = Path(__file__).parent / "static"


class Hub:
    """Fans events out to every open dashboard and collects approvals from them."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self.approvals: dict[str, asyncio.Future] = {}
        self.running: dict[str, asyncio.Task] = {}
        self.jarvis = Jarvis()

    async def broadcast(self, event: dict) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def request_approval(self, conv_id: str, tool: str, args: dict) -> tuple[bool, str]:
        if not self.clients:
            return False, "Nobody was at the dashboard to approve it."
        rid = uuid.uuid4().hex[:10]
        fut = asyncio.get_running_loop().create_future()
        self.approvals[rid] = fut
        await self.broadcast({"type": "approval_request", "request_id": rid,
                              "conversation_id": conv_id, "tool": tool, "input": args})
        try:
            return await asyncio.wait_for(fut, timeout=settings.approval_timeout)
        except asyncio.TimeoutError:
            return False, "No answer before the approval timed out."
        finally:
            self.approvals.pop(rid, None)
            await self.broadcast({"type": "approval_closed", "request_id": rid})

    def resolve_approval(self, rid: str, approved: bool, note: str = "") -> None:
        fut = self.approvals.get(rid)
        if fut and not fut.done():
            fut.set_result((approved, note))

    async def run(self, conv_id: str, text: str) -> None:
        async def emit(evt: dict) -> None:
            await self.broadcast({**evt, "conversation_id": conv_id})

        async def approve(cid: str, tool: str, args: dict) -> tuple[bool, str]:
            return await self.request_approval(cid, tool, args)

        try:
            await self.jarvis.run_turn(conv_id, text, emit, approve)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await emit({"type": "error", "text": f"{type(e).__name__}: {getattr(e, 'message', e)}"})
            await emit({"type": "turn_end"})
        finally:
            self.running.pop(conv_id, None)

    def start(self, conv_id: str, text: str) -> bool:
        if conv_id in self.running:
            return False
        self.running[conv_id] = asyncio.create_task(self.run(conv_id, text))
        return True


hub = Hub()


@asynccontextmanager
async def lifespan(app: FastAPI):
    plugins = toolmod.load_plugins()
    if plugins:
        print(f"[jarvis] plugins loaded: {', '.join(plugins)}")

    async def run_scheduled(conv_id: str, prompt: str) -> None:
        await hub.broadcast({"type": "conversation_created", "conversation_id": conv_id})
        hub.start(conv_id, prompt)

    async def tasks_changed() -> None:
        await hub.broadcast({"type": "tasks_changed"})

    sched = asyncio.create_task(scheduler_loop(run_scheduled, tasks_changed))
    print(f"[jarvis] online at http://{settings.host}:{settings.port}  (model {settings.model})")
    yield
    sched.cancel()


app = FastAPI(title="Jarvis", lifespan=lifespan)

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


@app.middleware("http")
async def local_only(request, call_next):
    # Blocks DNS-rebinding tricks when Jarvis listens on localhost only.
    host = request.headers.get("host", "").rsplit(":", 1)[0]
    if settings.host in ("127.0.0.1", "localhost") and host not in _LOCAL_HOSTS:
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("Forbidden host", status_code=403)
    return await call_next(request)


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/conversations")
async def list_conversations():
    return conversations.list()


@app.post("/api/conversations")
async def new_conversation():
    return conversations.create()


@app.get("/api/conversations/{cid}")
async def get_conversation(cid: str):
    conv = conversations.get(cid)
    if not conv:
        raise HTTPException(404)
    return {"id": conv["id"], "title": conv["title"], "items": history_for_display(conv),
            "running": cid in hub.running}


@app.delete("/api/conversations/{cid}")
async def delete_conversation(cid: str):
    if cid in hub.running:
        hub.running[cid].cancel()
    return {"deleted": conversations.delete(cid)}


@app.get("/api/memory")
async def list_memory():
    return memory.all()


@app.delete("/api/memory/{mid}")
async def delete_memory(mid: str):
    return {"deleted": memory.remove(mid)}


@app.get("/api/tasks")
async def list_tasks():
    return tasks.all()


@app.delete("/api/tasks/{tid}")
async def delete_task(tid: str):
    return {"deleted": tasks.remove(tid)}


@app.get("/api/status")
async def status():
    s = toolmod.REGISTRY["system_status"].func()
    return {**s, "model": settings.model, "effort": settings.effort,
            "auto_approve": settings.auto_approve, "features": hub.jarvis.features,
            "tools": sorted(toolmod.REGISTRY)}


# ── one-screen dashboard data ──

@app.get("/api/skills")
async def list_skills():
    return dashboard.public_skills()


@app.get("/api/today")
async def get_today():
    return await asyncio.to_thread(dashboard.today)


@app.post("/api/today/toggle")
async def toggle_today(line: int = Body(...), text: str = Body(...), done: bool = Body(...)):
    try:
        return await asyncio.to_thread(dashboard.toggle_item, line, text, done)
    except (ValueError, OSError) as e:
        raise HTTPException(409, str(e))


@app.get("/api/links")
async def get_links():
    return dashboard.list_links()


@app.post("/api/links")
async def post_link(url: str = Body(...), name: str = Body("")):
    try:
        return dashboard.add_link(url, name)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/links/{lid}")
async def delete_link(lid: str):
    return {"deleted": dashboard.remove_link(lid)}


@app.get("/api/vault")
async def get_vault():
    return await asyncio.to_thread(dashboard.vault_overview)


@app.get("/api/edgex")
async def get_edgex():
    return await asyncio.to_thread(dashboard.edgex_snapshot)


@app.get("/api/terminals")
async def get_terminals():
    return dashboard.terminals.state()


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    # Only accept the dashboard served from this machine (blocks other websites in your browser).
    origin = ws.headers.get("origin", "")
    host = ws.headers.get("host", "")
    local = settings.host in ("127.0.0.1", "localhost")
    if (origin and origin.split("://", 1)[-1] != host) or (
            local and host.rsplit(":", 1)[0] not in _LOCAL_HOSTS):
        await ws.close(code=4403)
        return
    await ws.accept()
    hub.clients.add(ws)
    try:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == "chat":
                text = (msg.get("text") or "").strip()
                if msg.get("skill"):
                    text = dashboard.skill_prompt(str(msg["skill"]), text)
                    if text is None:
                        await ws.send_json({"type": "error", "conversation_id": msg.get("conversation_id"),
                                            "text": "That skill no longer exists. Reload the dashboard."})
                        continue
                if not text:
                    continue
                cid = msg.get("conversation_id")
                if not cid or not conversations.get(cid):
                    cid = conversations.create()["id"]
                    await hub.broadcast({"type": "conversation_created", "conversation_id": cid})
                if not hub.start(cid, text):
                    await ws.send_json({"type": "error", "conversation_id": cid,
                                        "text": "I'm still working on this one. Stop me or wait."})
            elif kind == "approve":
                hub.resolve_approval(msg["request_id"], bool(msg.get("approved")), msg.get("note", ""))
            elif kind == "term_run" and settings.terminals:
                asyncio.create_task(dashboard.terminals.run(str(msg.get("term")), str(msg.get("command", "")),
                                                            hub.broadcast))
            elif kind == "term_kill" and settings.terminals:
                asyncio.create_task(dashboard.terminals.interrupt(str(msg.get("term"))))
            elif kind == "stop":
                task = hub.running.get(msg.get("conversation_id"))
                if task:
                    task.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(ws)
