"""Single-operator presentation server. Run one worker behind TLS or on loopback."""

import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

os.environ.setdefault("GRPC_DNS_RESOLVER", "native")

import grpc
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .access import OperatorAccess, public_domain
from .checks import LiveChecks, checks_router
from .live import LiveNetwork
from .live_scenarios import LiveScenarios
from .live_scenarios import router as live_scenarios_router
from .network import rpc
from .scenarios import Scenarios
from .telemetry import Registry, router

REMOTE = "node.pmwallet.m-xim.ru:443"
CASES = {"1", "2", "2b", "3", "4", "all", "cli", "nodes", "i1", "i2", "i3", "i4", "i5"}
SPEEDS = {"0.25x": 0.25, "0.5x": 0.5, "1x": 1, "2x": 2, "4x": 4, "8x": 8}


class Console:
    def __init__(self, *, automatic=False):
        self.automatic = automatic
        self.listeners = set()
        self.speed: float = 4 if automatic else 1
        self.task = None
        self.lab = None
        self.gate = asyncio.Event()
        self.gate.set()
        self.pace_changed = asyncio.Event()
        self.step = False
        self.events = []
        self.snapshots = []
        self.initial_state = {}
        self.cursor = -1
        self.case = ""
        self.status = "ready"
        self.state = {}

    def publish(self):
        for listener in self.listeners:
            listener.set()

    def current_state(self):
        if 0 <= self.cursor < len(self.snapshots):
            return self.snapshots[self.cursor]
        if self.cursor == -1 and self.initial_state:
            return self.initial_state
        return self.state

    async def reset(self):
        self.lab = Scenarios(self.record)
        await self.lab.setup()
        self.state = self.lab.snapshot()
        self.initial_state = self.state
        self.events = []
        self.snapshots = []
        self.cursor = -1
        self.status = "ready"
        self.case = ""
        self.publish()

    async def _pace(self):
        if self.lab.fast or not self.gate.is_set() or self.step:
            return
        started = time.monotonic()
        while self.gate.is_set() and not self.step:
            remaining = (0.95 / self.speed) - (time.monotonic() - started)
            if remaining <= 0:
                return
            self.pace_changed.clear()
            try:
                await asyncio.wait_for(self.pace_changed.wait(), min(remaining, 0.25))
            except TimeoutError:
                pass

    async def record(self, src, dst, op, text, kind, data):
        state = await asyncio.to_thread(self.lab.snapshot)
        self.events.append(
            {
                "src": src,
                "dst": dst,
                "op": op,
                "text": text,
                "kind": kind,
                "data": data,
                "time": time.time(),
            }
        )
        self.snapshots.append(state)
        self.state = state
        self.cursor = len(self.events) - 1
        self.publish()
        await self._pace()
        await self.gate.wait()
        if self.step:
            self.step = False
            self.gate.clear()

    async def execute(self, case):
        try:
            if self.lab is not None:
                await self.lab.close()
            if case == "reset":
                await self.reset()
                return
            if case == "cli":
                from .cli_scenarios import CliScenarios
                self.lab = CliScenarios(self.record)
            else:
                self.lab = Scenarios(self.record)
            await self.lab.run(case)
            self.status = "passed"
        except Exception as e:
            logging.getLogger(__name__).exception("Scenario %s failed", case)
            step = self.events[-1] if self.events else None
            if isinstance(e, TimeoutError):
                message = "Истекло время ожидания ответа"
            elif isinstance(e, grpc.aio.AioRpcError):
                message = f"Ошибка gRPC ({e.code().name})"
                if e.details():
                    message += f" — {e.details()}"
            elif isinstance(e, (AssertionError, ValueError)) and str(e):
                message = str(e)
            else:
                message = "Внутренняя ошибка стенда. Подробности записаны в журнал сервера"
            if step:
                message += f". Последний шаг — {step['op']}: {step['text']}"
            self.status = "failed"
            self.events.append(
                {
                    "src": "",
                    "dst": "",
                    "op": type(e).__name__,
                    "text": message,
                    "kind": "error",
                    "data": {},
                    "time": time.time(),
                }
            )
            self.snapshots.append(self.state)
            self.cursor = len(self.events) - 1
        finally:
            self.publish()

    async def control(self, action, *, paused=False, step: int | None = None):
        busy = self.task and not self.task.done()
        if self.automatic and action not in CASES | {"stop", "reset"}:
            raise HTTPException(400, "Автоматический прогон выполняется без пошагового управления")
        if action in CASES or action == "reset":
            if busy:
                raise HTTPException(409, "Прогон уже идёт")
            if paused and not self.automatic:
                self.gate.clear()
            else:
                self.gate.set()
            self.step = False
            self.status = "running"
            self.events = []
            self.snapshots = []
            self.initial_state = {}
            self.cursor = -1
            self.case = action
            self.state = {}
            self.pace_changed.set()
            self.task = asyncio.create_task(self.execute(action))
        elif action == "pause" and busy:
            self.step = False
            self.gate.clear()
            self.pace_changed.set()
        elif action == "resume" and busy:
            self.cursor = len(self.events) - 1
            self.step = False
            self.gate.set()
            self.pace_changed.set()
        elif action == "prev":
            if not self.events:
                raise HTTPException(400, "Нет записанных шагов")
            if busy:
                self.step = False
                self.gate.clear()
                self.pace_changed.set()
            if self.cursor > 0:
                self.cursor -= 1
        elif action in ("step", "next"):
            if self.events and self.cursor < len(self.events) - 1:
                if busy:
                    self.step = False
                    self.gate.clear()
                    self.pace_changed.set()
                self.cursor += 1
            elif busy:
                self.step = True
                self.gate.set()
                self.pace_changed.set()
            elif not self.events:
                raise HTTPException(400, "Команда недоступна")
        elif action == "goto":
            if step is None or not (0 <= step < len(self.events)):
                raise HTTPException(400, "Неверный номер шага")
            if busy:
                self.step = False
                self.gate.clear()
                self.pace_changed.set()
            self.cursor = step
        elif action == "stop" and busy:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.status = "stopped"
            self.pace_changed.set()
        elif action in SPEEDS:
            self.speed = SPEEDS[action]
            self.pace_changed.set()
        else:
            raise HTTPException(400, "Команда недоступна")
        self.publish()

    async def close(self):
        if self.task and not self.task.done():
            await self.control("stop")
        if self.lab is not None:
            await self.lab.close()

    async def stream(self):
        listener = asyncio.Event()
        self.listeners.add(listener)
        listener.set()
        sent = None
        cursor = 0
        try:
            while True:
                try:
                    await asyncio.wait_for(listener.wait(), 12)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                listener.clear()
                reset = sent is not self.events
                if reset:
                    sent = self.events
                    cursor = 0
                active_event = sent[self.cursor] if 0 <= self.cursor < len(sent) else None
                frame = {
                    "state": self.current_state(),
                    "status": self.status,
                    "error": sent[-1]["text"] if self.status == "failed" else None,
                    "case": self.case,
                    "paused": not self.gate.is_set() or self.step,
                    "speed": self.speed,
                    "stepIndex": self.cursor,
                    "totalSteps": len(sent),
                    "atLatest": self.cursor >= len(sent) - 1,
                    "activeEvent": active_event,
                    "reset": reset,
                    "events": sent[cursor:],
                }
                cursor = len(sent)
                yield "data: " + json.dumps(frame, ensure_ascii=False) + "\n\n"
        finally:
            self.listeners.discard(listener)


@asynccontextmanager
async def lifespan(app):
    app.state.registry = Registry()
    temp = tempfile.TemporaryDirectory(prefix="pm-live-")
    live = app.state.live = LiveNetwork(Path(os.getenv("DEMO_LIVE_DATA") or temp.name))
    live.registry = app.state.registry
    app.state.checks = LiveChecks(live)
    app.state.live_scenarios = LiveScenarios(app.state.checks)
    console = app.state.console = Console()
    try:
        await console.reset()
        if os.getenv("DEMO_LIVE_AUTO", "1") == "1":
            await live.start()
        async with grpc.aio.secure_channel(REMOTE, grpc.ssl_channel_credentials()) as channel:
            app.state.client = rpc.NodeServiceStub(channel)
            yield
    finally:
        await app.state.live_scenarios.stop(force=True)
        await live.stop()
        temp.cleanup()
        await console.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.include_router(router)
app.include_router(checks_router)
app.include_router(live_scenarios_router)
domain = public_domain()
hosts = ["127.0.0.1", "localhost"]
if domain:
    hosts.append(domain)
    app.add_middleware(OperatorAccess)
else:
    hosts.append("testserver")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/activity")
async def activity():
    return StreamingResponse(
        app.state.live.stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/live")
async def live_status():
    return JSONResponse(await app.state.live.snapshot(), headers={"Cache-Control": "no-store"})


@app.post("/api/live/{action}")
async def live_control(action: str, request: Request):
    if request.headers.get("x-pm-demo") != "1":
        raise HTTPException(403)
    live = app.state.live
    if action == "start":
        await live.start()
    elif action == "stop":
        await app.state.live_scenarios.stop()
        await live.stop()
    else:
        raise HTTPException(404)
    return await live.snapshot()


@app.post("/api/live/nodes/{index}/{action}")
async def live_node_control(index: int, action: str, request: Request):
    if request.headers.get("x-pm-demo") != "1":
        raise HTTPException(403)
    live = app.state.live
    if index not in live.node_indices:
        raise HTTPException(404, "Локальная нода не найдена")
    if action == "start":
        await live.start_node(index)
    elif action == "stop":
        await app.state.live_scenarios.stop()
        await live.stop_node(index)
    else:
        raise HTTPException(404)
    return await live.snapshot()


@app.get("/api/live/nodes/{index}/shards")
async def live_node_shards(index: int, limit: int = 32):
    limit = max(1, min(limit, 128))
    try:
        data = await app.state.live.shard_details(index, block_limit=limit)
    except KeyError as exc:
        raise HTTPException(404, "Локальная нода не запущена") from exc
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/live/nodes/{index}/blocks/{block_hash}")
async def live_node_block(index: int, block_hash: str):
    key = block_hash.lower()
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise HTTPException(422, "Ожидается 64 шестнадцатеричных символа")
    try:
        data = await app.state.live.inspect_block(index, key)
    except KeyError as exc:
        raise HTTPException(404, "Локальная нода не запущена") from exc
    if data is None:
        raise HTTPException(404, "Блок не найден")
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


PlanMode = Literal["guided", "automatic"]


def plan_console(mode):
    return app.state.console


@app.get("/api/events")
async def events(mode: PlanMode = "guided"):
    return StreamingResponse(
        plan_console(mode).stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/control/{action}")
async def control(
    action: str,
    request: Request,
    mode: PlanMode = "guided",
    paused: bool = False,
    step: int | None = None,
):
    if request.headers.get("x-pm-demo") != "1":
        raise HTTPException(403)
    await plan_console(mode).control(action, paused=paused, step=step)
    return {"ok": True}


@app.get("/api/remote")
async def remote(key: str = "00" * 32, tx: bool = False):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key.lower()):
        raise HTTPException(422, "Ожидается 64 шестнадцатеричных символа")
    try:
        async with asyncio.timeout(5):
            if tx:
                r = await app.state.client.get_transaction_status(
                    rpc.GetTransactionStatusRequest(tx_id=key.lower())
                )
                return {"status": r.status.name, "confirmations": r.confirmations}
            r = await app.state.client.get_balance(
                rpc.GetBalanceRequest(address=bytes.fromhex(key))
            )
            return {"balance": str(r.balance), "height": r.block_height}
    except (TimeoutError, grpc.aio.AioRpcError) as e:
        raise HTTPException(503, "Нет ответа от ноды по TLS") from e


static = Path(os.getenv("OBS_FRONTEND_DIST") or Path(__file__).resolve().parents[3] / "frontend" / "dist")


@app.get("/", include_in_schema=False)
async def dashboard():
    index = static / "index.html"
    if not index.is_file():
        raise HTTPException(
            503, "Соберите интерфейс в services/obs/frontend: npm ci && npm run build"
        )
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


app.mount("/assets", StaticFiles(directory=static / "assets", check_dir=False))
