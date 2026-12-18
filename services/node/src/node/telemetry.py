"""Optional outbound snapshots. Monitoring failures must not stop consensus."""

import asyncio
import json
import time
from collections import deque
from urllib.request import HTTPRedirectHandler, Request, build_opener

import structlog

from node.config import NodeConfig
from node.p2p.address import MAX_PEERS
from node.p2p.service import P2PService
from node.store import NodeStore

log = structlog.get_logger("node.telemetry")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_snapshot(url: str, token: str, snapshot: dict) -> None:
    request = Request(
        url.rstrip("/") + "/api/nodes",
        data=json.dumps(snapshot).encode(),
        headers={"Content-Type": "application/json", "X-PM-Node": "1"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with build_opener(NoRedirect).open(request, timeout=3):
        pass


class HttpTelemetrySink:
    """Send telemetry snapshots to an HTTP collector without following redirects."""

    def __init__(self, url: str, token: str):
        self.url = url
        self.token = token

    async def __call__(self, snapshot: dict) -> None:
        await asyncio.to_thread(post_snapshot, self.url, self.token, snapshot)


class TelemetryService:
    """Collect and deliver bounded activity batches independently of node operation.

    Delivery is retried after failure. Events buffered while offline may be dropped
    when the buffer is full; an ambiguous HTTP failure may cause a duplicate batch.
    """

    def __init__(self, config: NodeConfig, store: NodeStore, p2p: P2PService | None, *, sink=None):
        self.config = config
        self.store = store
        self.p2p = p2p
        self.sink = (
            sink
            if sink is not None
            else HttpTelemetrySink(config.telemetry_url, config.telemetry_token)
        )
        self.address = str(config.advertised_peer) if config.advertised_peer else ""
        self.node_id = (
            config.telemetry_id.strip() or self.address or f"{config.http_host}:{config.http_port}"
        )
        self.activity = deque(maxlen=64)
        self.ready = asyncio.Event()
        self.task: asyncio.Task | None = None
        self._unsubscribe = None

    def observe(self, peer, outbound, kind, ref):
        self.activity.append(
            {
                "peer": peer,
                "outbound": outbound,
                "kind": kind,
                "ref": ref,
                "at": int(time.time() * 1000),
            }
        )
        self.ready.set()

    async def start(self):
        if self.task is not None:
            raise RuntimeError("Telemetry service is already running")
        if self.p2p:
            self._unsubscribe = self.p2p.subscribe_activity(self.observe)
        self.task = asyncio.create_task(self._run(), name="node-telemetry")

    async def close(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def _snapshot(self, batch):
        genesis, height, tip = await self.store.canonical_summary()
        peers = []
        if self.p2p:
            peers = sorted(map(str, self.p2p.sessions))
            peers.extend(sorted(map(str, self.p2p.peers.difference(self.p2p.sessions))))
        return {
            "activity": batch,
            "id": self.node_id,
            "address": self.address,
            "genesis": genesis.hex(),
            "height": height,
            "tip": tip.hex(),
            "mempool": await self.store.pending_count(),
            "peers": peers[:MAX_PEERS],
            "sessions": sorted(map(str, self.p2p.sessions))[:MAX_PEERS] if self.p2p else [],
        }

    async def _run(self):
        failed = False
        batch = None
        while True:
            try:
                if batch is None:
                    batch = list(self.activity)
                    self.activity.clear()
                    self.ready.clear()
                await self.sink(await self._snapshot(batch))
                batch = None
                if failed:
                    log.info("Telemetry restored")
                failed = False
            except Exception as exc:  # noqa: BLE001 - isolate monitoring from node failures
                if not failed:
                    log.warning("Telemetry unavailable", error=str(exc))
                failed = True
            if failed:
                await asyncio.sleep(3)
            else:
                try:
                    await asyncio.wait_for(self.ready.wait(), 3)
                    await asyncio.sleep(0.15)
                except TimeoutError:
                    pass


async def report_nodes(config: NodeConfig, store: NodeStore, p2p: P2PService | None, *, sink=None):
    """Run the telemetry service until cancelled (legacy task entry point)."""
    async with TelemetryService(config, store, p2p, sink=sink) as service:
        await service.task
