"""Manage two real peers independently of the isolated test-plan network."""

import asyncio
import json
import logging
import math
import os
import secrets
import socket
import time
from collections import deque
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path

import grpc
from core.block import Block
from dishka import make_async_container
from node.config import NodeConfig
from node.di import NodeProvider
from node.grpc.mining_service import MiningService
from node.grpc.server import NodeGrpcServer
from node.grpc.service import NodeService
from node.p2p.address import PeerAddress
from node.p2p.service import P2PService
from node.storage.blocks import BlockStorage
from node.store import NodeStore

from .network import rpc

log = logging.getLogger(__name__)
DEFAULT_SEED = "node.pmwallet.m-xim.ru:6001"
HOST = "127.0.0.1"


class ObservedMining(MiningService):
    def __init__(self, store, network, index):
        super().__init__(store)
        self.network = network
        self.index = index

    async def get_block_template(self, message):
        result = await super().get_block_template(message)
        self.network.miner_seen[self.index] = time.monotonic()
        self.network.emit(
            self.network.address(self.index), f"miner:{self.index}", "GetBlockTemplate"
        )
        return result

    async def submit_mined_block(self, message):
        self.network.miner_seen[self.index] = time.monotonic()
        self.network.emit(f"miner:{self.index}", self.network.address(self.index), "SubmitBlock")
        return await super().submit_mined_block(message)


def port_offset(root):
    # Shard endpoints are persisted in each node DB. Reuse the original ports on restart.
    file = root / "port-offset"
    if file.exists():
        return int(file.read_text())
    for offset in range(0, 50000, 1000):
        try:
            for base in (5200, 5300, 5400, 6100):
                for i in (1, 2):
                    with socket.socket() as sock:
                        sock.bind((HOST, base + offset + i))
        except OSError:
            continue
        file.write_text(str(offset))
        return offset
    raise OSError("No free port group for the live nodes")


class LiveNetwork:
    def __init__(self, root: Path):
        self.root = root
        self.seeds = sorted(
            {
                str(PeerAddress.parse(item, 6001))
                for item in os.getenv("DEMO_P2P_SEEDS", DEFAULT_SEED).split(",")
                if item.strip()
            }
        )
        self.listeners = set()
        self.lock = asyncio.Lock()
        self.nodes = {}
        self.clients = {}
        self.miner_seen = {}
        self.tip_history = {}
        self.stack = None
        self.error = None

    def publish(self, event):
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    async def stream(self):
        queue = asyncio.Queue(maxsize=256)
        self.listeners.add(queue)
        try:
            yield "retry: 1500\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 12)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                yield "data: " + json.dumps(event) + "\n\n"
        finally:
            self.listeners.discard(queue)

    def aliases(self):
        return {str(p.advertised_peer): self.address(i) for i, (_, p) in self.nodes.items()}

    def address(self, i):
        return f"{HOST}:{6100 + self.offset + i}"

    def emit(self, src, dst, kind, ref=None, **data):
        self.publish(
            {
                "src": src,
                "dst": dst,
                "kind": kind,
                "ref": ref,
                "at": int(time.time() * 1000),
                **data,
            }
        )

    def observe_shard(self, i, endpoint, kind, height, ref):
        node, shard = self.address(i), f"shard:{i}"
        src, dst = (node, shard) if kind == "PutBlock" else (shard, node)
        self.emit(src, dst, kind, ref, height=height, endpoint=endpoint)

    def observe_store(self, i, item):
        node = self.address(i)
        if isinstance(item, Block):
            self.tip_history[i].append((item.header.height, item.block_hash))
            self.emit(
                node,
                node,
                "TipChanged",
                item.block_hash.hex(),
                height=item.header.height,
                transactions=len(item.transactions) - 1,
            )
        else:
            self.emit(node, node, "MempoolAccepted", item.tx_id)
        self.publish({"refresh": True})

    def observe(self, i, address, outbound, kind, ref):
        if not self.listeners:
            return
        local = self.address(i)
        aliases = self.aliases()
        remote = aliases.get(address, address)
        # Each local-to-local frame is visible twice. Keep the sending side.
        if not outbound and remote in aliases.values():
            return
        src, dst = (local, remote) if outbound else (remote, local)
        self.emit(src, dst, kind, ref, observed=local)

    def report(self, node, registry):
        if not self.listeners:
            return
        local = self.aliases()
        addresses = set(local) | set(local.values())
        sender = node.address or "id:" + node.id
        if sender in addresses:
            return
        online = {
            n.address
            for seen, n in registry.nodes.values()
            if time.monotonic() - seen < 15 and n.activity is not None
        }
        for event in node.activity or []:
            if event.peer in addresses or (not event.outbound and event.peer in online):
                continue
            src, dst = (sender, event.peer) if event.outbound else (event.peer, sender)
            self.publish(
                {
                    "src": src,
                    "dst": dst,
                    "kind": event.kind,
                    "ref": event.ref,
                    "at": event.at,
                    "observed": sender,
                }
            )

    async def start(self):
        async with self.lock:
            if self.stack:
                return
            self.error = None
            async with AsyncExitStack() as stack:
                try:
                    self.root.mkdir(parents=True, exist_ok=True)
                    self.offset = port_offset(self.root)
                    identity = self.root / "network-id"
                    if not identity.exists():
                        identity.write_text(secrets.token_hex(10))
                    suffix = identity.read_text().strip()
                    mempool_interval = float(os.getenv("P2P_MEMPOOL_INTERVAL", "30"))
                    if not math.isfinite(mempool_interval) or mempool_interval <= 0:
                        raise ValueError("P2P_MEMPOOL_INTERVAL must be finite and positive")
                    nodes, clients, tips = {}, {}, {}
                    for i in (1, 2):
                        seeds = list(self.seeds)
                        if i == 2:
                            seeds.append(f"{HOST}:{6101 + self.offset}")
                        config = NodeConfig(
                            database_path=str(self.root / f"node{i}.db"),
                            local_shard_port=5400 + self.offset + i,
                            p2p_host=HOST,
                            p2p_port=6100 + self.offset + i,
                            p2p_advertise=f"demo-{suffix}-{i}.invalid",
                            p2p_seeds=",".join(seeds),
                            p2p_mempool_interval=mempool_interval,
                            genesis_difficulty_bits=int(
                                os.getenv("DEMO_GENESIS_DIFFICULTY_BITS", "20")
                            ),
                            genesis_file=os.getenv("DEMO_GENESIS_FILE") or None,
                        )
                        container = await stack.enter_async_context(
                            make_async_container(NodeProvider(config))
                        )
                        store = await container.get(NodeStore)
                        tip = await store.get_tip_header()
                        if tip.difficulty_bits != config.genesis_difficulty_bits:
                            raise ValueError("Stored chain has a different difficulty")
                        tips[i] = deque([(tip.height, tip.block_hash)], maxlen=32)
                        for service, port in (
                            (await container.get(NodeService), 5200 + self.offset + i),
                            (ObservedMining(store, self, i), 5300 + self.offset + i),
                        ):
                            server = NodeGrpcServer([service])
                            await server.start(HOST, port)
                            await stack.enter_async_context(server)
                        channel = await stack.enter_async_context(
                            grpc.aio.insecure_channel(f"{HOST}:{5200 + self.offset + i}")
                        )
                        clients[i] = rpc.NodeServiceStub(channel)
                        storage = await container.get(BlockStorage)
                        storage.on_shard_activity = partial(self.observe_shard, i)
                        nodes[i] = (store, await container.get(P2PService))
                    self.nodes = nodes
                    self.clients = clients
                    self.tip_history = tips
                    for i, (store, peer) in nodes.items():
                        peer.on_activity = partial(self.observe, i)
                        stack.callback(store.subscribe(partial(self.observe_store, i)))
                    self.stack = stack.pop_all()
                    self.publish({"refresh": True})
                except Exception:
                    log.exception("Failed to start local peers")
                    self.error = "Не удалось запустить узлы. Проверьте порты, каталог данных и параметры genesis."

    async def stop(self):
        async with self.lock:
            if self.stack:
                await self.stack.aclose()
            self.nodes.clear()
            self.clients.clear()
            self.miner_seen.clear()
            self.tip_history.clear()
            self.publish({"refresh": True})
            self.stack = None
            self.error = None

    async def snapshot(self):
        async with self.lock:
            nodes = []
            aliases = self.aliases()
            for i, (store, peer) in self.nodes.items():
                genesis, height, tip = await store.canonical_summary()
                connections = [
                    {
                        "address": aliases.get(str(addr), str(addr)),
                        "outgoing": s.outgoing,
                        "height": s.remote_height,
                        "tip": s.remote_tip,
                        "synced": s.initialized,
                    }
                    for addr, s in peer.sessions.items()
                ]
                nodes.append(
                    {
                        "id": f"Node {i}",
                        "address": self.address(i),
                        "grpc": f"{HOST}:{5200 + self.offset + i}",
                        "mining": f"{HOST}:{5300 + self.offset + i}",
                        "miner_active": time.monotonic() - self.miner_seen.get(i, -math.inf) < 60,
                        "shard": f"{HOST}:{5400 + self.offset + i}",
                        "identity": str(peer.advertised_peer),
                        "height": height,
                        "genesis": genesis.hex(),
                        "tip": tip.hex(),
                        "mempool": await store.pending_count(),
                        "connections": connections,
                        "peers": sorted(map(str, peer.peers)),
                        "failures": {str(k): v for k, v in peer.failures.items()},
                    }
                )
            return {
                "running": bool(self.stack),
                "nodes": nodes,
                "seeds": self.seeds,
                "error": self.error,
            }


def main():
    import uvicorn

    os.environ.setdefault("DEMO_LIVE_AUTO", "1")
    uvicorn.run(
        "services.demonstration.app:app",
        host=os.getenv("DEMO_HOST", HOST),
        port=int(os.getenv("DEMO_PORT", "8788")),
        loop="asyncio",
    )


if __name__ == "__main__":
    main()
