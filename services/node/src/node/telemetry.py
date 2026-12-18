"""Optional outbound snapshots. Monitoring failures must not stop consensus."""

import asyncio
import json
import time
from collections import deque
from urllib.request import HTTPRedirectHandler, Request, build_opener

import structlog

from node.config import NodeConfig
from node.grpc.mining_service import MiningService
from node.p2p.address import MAX_PEERS
from node.p2p.service import P2PService
from node.storage.blocks import BlockStorage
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

    def __init__(
        self,
        config: NodeConfig,
        store: NodeStore,
        p2p: P2PService | None,
        *,
        sink=None,
        storage: BlockStorage | None = None,
        mining: MiningService | None = None,
    ):
        self.config = config
        self.store = store
        self.p2p = p2p
        self.storage = storage
        self.mining = mining
        self.sink = (
            sink
            if sink is not None
            else HttpTelemetrySink(config.telemetry_url, config.telemetry_token)
        )
        self.address = str(config.advertised_peer) if config.advertised_peer else ""
        store_id = getattr(store, "node_id", None)
        p2p_id = getattr(p2p, "node_id", None) if p2p else None
        self.node_id = (
            store_id or p2p_id or self.address or f"{config.http_host}:{config.http_port}"
        )
        self.node_name = getattr(config, "node_name", "").strip() or self.address or self.node_id
        self.activity = deque(maxlen=64)
        self.ready = asyncio.Event()
        self.task: asyncio.Task | None = None
        self._unsubscribe = None
        self._prev_shard_cb = None
        self._prev_mining_cb = None
        self._shard_stats: dict[str, dict] = {}
        self._miner_stats = {
            "last_seen": float("-inf"),
            "templates": 0,
            "submitted": 0,
            "last_height": None,
        }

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

    def _observe_shard(self, endpoint: str, kind: str, height: int, ref: str) -> None:
        stats = self._shard_stats.setdefault(
            endpoint, {"writes": 0, "reads": 0, "last_op": None, "last_height": None}
        )
        if kind == "PutBlock":
            stats["writes"] += 1
        elif kind == "GetBlock":
            stats["reads"] += 1
        stats["last_op"] = kind
        stats["last_height"] = height
        self.observe(f"shard:{endpoint}", kind == "PutBlock", kind, ref)
        if self._prev_shard_cb is not None:
            self._prev_shard_cb(endpoint, kind, height, ref)

    def _observe_mining(
        self, miner_address: str, kind: str, height: int, ref: str | None
    ) -> None:
        self._miner_stats["last_seen"] = time.monotonic()
        self._miner_stats["last_height"] = height
        if kind == "GetBlockTemplate":
            self._miner_stats["templates"] += 1
        elif kind == "SubmitBlock":
            self._miner_stats["submitted"] += 1
        self.observe(f"miner:{self.node_id}", kind == "GetBlockTemplate", kind, ref)
        if self._prev_mining_cb is not None:
            self._prev_mining_cb(miner_address, kind, height, ref)

    async def start(self):
        if self.task is not None:
            raise RuntimeError("Telemetry service is already running")
        if hasattr(self.store, "get_node_id") and getattr(self.store, "node_id", None) is None:
            self.node_id = await self.store.get_node_id()
            if not getattr(self.config, "node_name", "").strip() and not self.address:
                self.node_name = self.node_id
        if self.p2p:
            self._unsubscribe = self.p2p.subscribe_activity(self.observe)
        if self.storage is not None:
            self._prev_shard_cb = self.storage.on_shard_activity
            self.storage.on_shard_activity = self._observe_shard
        if self.mining is not None:
            self._prev_mining_cb = self.mining.on_mining_activity
            self.mining.on_mining_activity = self._observe_mining
        self.task = asyncio.create_task(self._run(), name="node-telemetry")

    async def close(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self.storage is not None and self.storage.on_shard_activity == self._observe_shard:
            self.storage.on_shard_activity = self._prev_shard_cb
            self._prev_shard_cb = None
        if self.mining is not None and self.mining.on_mining_activity == self._observe_mining:
            self.mining.on_mining_activity = self._prev_mining_cb
            self._prev_mining_cb = None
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
        sessions = []
        if self.p2p:
            connected_addresses = {
                session.peer_address
                for session in self.p2p.sessions.values()
                if session.peer_address is not None
            }
            sessions = sorted(self.p2p.sessions)
            peers = [*sessions, *sorted(map(str, self.p2p.peers - connected_addresses))]
        snapshot = {
            "activity": batch,
            "id": self.node_id,
            "name": self.node_name,
            "address": self.address,
            "genesis": genesis.hex(),
            "height": height,
            "tip": tip.hex(),
            "mempool": await self.store.pending_count(),
            "peers": peers[:MAX_PEERS],
            "sessions": sessions[:MAX_PEERS],
        }
        if self.storage is not None:
            rows = await self.storage.shard_summary()
            for row in rows:
                stats = self._shard_stats.get(row["endpoint"], {})
                row["writes"] = stats.get("writes", 0)
                row["reads"] = stats.get("reads", 0)
                row["last_op"] = stats.get("last_op")
                row["last_height"] = stats.get("last_height")
            snapshot["shards"] = rows
            if hasattr(self.storage, "chain_blocks"):
                snapshot["blocks"] = await self.storage.chain_blocks(limit=48)
        if self.mining is not None:
            snapshot["miner"] = {
                "active": time.monotonic() - self._miner_stats["last_seen"] < 60,
                "templates": self._miner_stats["templates"],
                "submitted": self._miner_stats["submitted"],
                "last_height": self._miner_stats["last_height"],
            }
        return snapshot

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
