"""Manage two real peers independently of the isolated test-plan network."""

import asyncio
import logging
import math
import os
import secrets
import socket
from contextlib import AsyncExitStack
from pathlib import Path

from dishka import make_async_container
from node.config import NodeConfig
from node.di import NodeProvider
from node.grpc.mining_service import MiningService
from node.grpc.server import NodeGrpcServer
from node.grpc.service import NodeService
from node.p2p.address import PeerAddress
from node.p2p.service import P2PService
from node.store import NodeStore

log = logging.getLogger(__name__)
DEFAULT_SEED = "node.pmwallet.m-xim.ru:6001"
HOST = "127.0.0.1"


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
        self.lock = asyncio.Lock()
        self.nodes = {}
        self.stack = None
        self.error = None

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
                    nodes = {}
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
                        for service, port in (
                            (NodeService, 5200 + self.offset + i),
                            (MiningService, 5300 + self.offset + i),
                        ):
                            server = NodeGrpcServer([await container.get(service)])
                            await server.start(HOST, port)
                            await stack.enter_async_context(server)
                        nodes[i] = (store, await container.get(P2PService))
                    self.nodes = nodes
                    self.stack = stack.pop_all()
                except Exception:
                    log.exception("Failed to start local peers")
                    self.error = "Не удалось запустить узлы. Проверьте порты, каталог данных и параметры genesis."

    async def stop(self):
        async with self.lock:
            if self.stack:
                await self.stack.aclose()
            self.nodes.clear()
            self.stack = None
            self.error = None

    async def snapshot(self):
        async with self.lock:
            nodes = []
            aliases = {
                str(p.advertised_peer): f"{HOST}:{6100 + self.offset + i}"
                for i, (_, p) in self.nodes.items()
            }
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
                        "address": f"{HOST}:{6100 + self.offset + i}",
                        "grpc": f"{HOST}:{5200 + self.offset + i}",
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
