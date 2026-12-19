"""Manage two real peers independently of the isolated test-plan network."""

import asyncio
import json
import logging
import math
import os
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
from node.telemetry import report_nodes

from .network import rpc
from .telemetry import Snapshot, accept_snapshot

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
        block = Block.from_bytes(result.block)
        now = time.monotonic()
        self.network.miner_seen[self.index] = now
        stats = self.network.miner_stats.setdefault(
            self.index, {"templates": 0, "submitted": 0, "last_height": None, "last_at": None}
        )
        stats["templates"] += 1
        stats["last_height"] = block.header.height
        stats["last_at"] = int(time.time() * 1000)
        self.network.emit(
            self.network.address(self.index),
            f"miner:{self.index}",
            "GetBlockTemplate",
            height=block.header.height,
        )
        return result

    async def submit_mined_block(self, message):
        now = time.monotonic()
        self.network.miner_seen[self.index] = now
        height = None
        try:
            height = Block.from_bytes(message.block).header.height
        except ValueError:
            pass
        stats = self.network.miner_stats.setdefault(
            self.index, {"templates": 0, "submitted": 0, "last_height": None, "last_at": None}
        )
        stats["submitted"] += 1
        if height is not None:
            stats["last_height"] = height
        stats["last_at"] = int(time.time() * 1000)
        self.network.emit(
            f"miner:{self.index}",
            self.network.address(self.index),
            "SubmitBlock",
            height=height,
        )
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
        self.node_indices = (1, 2)
        self.node_stacks: dict[int, AsyncExitStack] = {}
        self.nodes = {}
        self.storages = {}
        self.clients = {}
        self.miner_seen = {}
        self.miner_stats = {}
        self.shard_stats = {}
        self.tip_history = {}
        self.offset: int | None = None
        self.error = None
        self.registry = None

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
        mapping = {}
        for i, (_, p) in self.nodes.items():
            local_address = self.address(i)
            if getattr(p, "node_id", None):
                mapping[p.node_id] = local_address
            if getattr(p, "advertised_peer", None):
                mapping[str(p.advertised_peer)] = local_address
        return mapping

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
        stats = self.shard_stats.setdefault(i, {}).setdefault(
            endpoint,
            {"writes": 0, "reads": 0, "last_op": None, "last_height": None, "last_at": None},
        )
        if kind == "PutBlock":
            stats["writes"] += 1
        elif kind == "GetBlock":
            stats["reads"] += 1
        stats["last_op"] = kind
        stats["last_height"] = height
        stats["last_at"] = int(time.time() * 1000)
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

    def report(self, node, registry):
        if not self.listeners:
            return
        aliases = self.aliases()
        for _, reported in registry.nodes.values():
            key = aliases.get(reported.id) or (
                aliases.get(reported.address) if reported.address else None
            )
            if key is None:
                key = reported.address or f"id:{reported.id}"
            aliases[reported.id] = key
            if reported.address:
                aliases[reported.address] = key

        def resolve(key):
            return aliases.get(key, key)

        sender = (
            aliases[node.id]
            if node.id in aliases
            else (resolve(node.address) if node.address else "id:" + node.id)
        )
        online = {
            resolve(n.id)
            for seen, n in registry.nodes.values()
            if time.monotonic() - seen < 15 and n.activity is not None
        }
        for event in node.activity or []:
            if event.peer.startswith("shard:"):
                endpoint = event.peer.removeprefix("shard:")
                peer = f"shard:{sender}:{endpoint}"
                src, dst = (sender, peer) if event.outbound else (peer, sender)
            elif event.peer.startswith("miner:"):
                peer = f"miner:{sender}"
                src, dst = (sender, peer) if event.outbound else (peer, sender)
            else:
                peer = resolve(event.peer)
                # Prefer the sender's observation when both ends report telemetry.
                if not event.outbound and peer in online:
                    continue
                src, dst = (sender, peer) if event.outbound else (peer, sender)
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

    def _ensure_env(self):
        self.root.mkdir(parents=True, exist_ok=True)
        if self.offset is None:
            self.offset = port_offset(self.root)
        mempool_interval = float(os.getenv("P2P_MEMPOOL_INTERVAL", "30"))
        if not math.isfinite(mempool_interval) or mempool_interval <= 0:
            raise ValueError("P2P_MEMPOOL_INTERVAL must be finite and positive")
        return mempool_interval

    async def _start_one(self, i: int):
        if i in self.nodes:
            return
        mempool_interval = self._ensure_env()
        async with AsyncExitStack() as stack:
            seeds = list(self.seeds)
            if i == 2:
                seeds.append(f"{HOST}:{6101 + self.offset}")
            elif 2 in self.nodes:
                seeds.append(f"{HOST}:{6102 + self.offset}")
            config = NodeConfig(
                database_path=str(self.root / f"node{i}.db"),
                local_shard_port=5400 + self.offset + i,
                node_name=f"Node {i}",
                p2p_host=HOST,
                p2p_port=6100 + self.offset + i,
                p2p_seeds=",".join(seeds),
                p2p_mempool_interval=mempool_interval,
                genesis_difficulty_bits=int(os.getenv("DEMO_GENESIS_DIFFICULTY_BITS", "20")),
                genesis_file=os.getenv("DEMO_GENESIS_FILE") or None,
            )
            container = await stack.enter_async_context(make_async_container(NodeProvider(config)))
            store = await container.get(NodeStore)
            tip = await store.get_tip_header()
            genesis_hash, _, _ = await store.canonical_summary()
            genesis = await store.read_block(genesis_hash)
            if genesis is None or genesis.header.difficulty_bits != config.genesis_difficulty_bits:
                raise ValueError("Stored chain has a different difficulty")
            tips = deque([(tip.height, tip.block_hash)], maxlen=32)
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
            client = rpc.NodeServiceStub(channel)
            storage = await container.get(BlockStorage)
            storage.on_shard_activity = partial(self.observe_shard, i)
            peer = await container.get(P2PService)
            self.nodes[i] = (store, peer)
            self.storages[i] = storage
            self.clients[i] = client
            self.tip_history[i] = tips
            stack.callback(store.subscribe(partial(self.observe_store, i)))
            if self.registry is not None:

                async def sink(snapshot):
                    accept_snapshot(self.registry, self, Snapshot.model_validate(snapshot))

                task = asyncio.create_task(report_nodes(config, store, peer, sink=sink))

                async def stop_reporter(task=task):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

                stack.push_async_callback(stop_reporter)
            self.node_stacks[i] = stack.pop_all()

    async def _stop_one(self, i: int):
        stack = self.node_stacks.pop(i, None)
        entry = self.nodes.pop(i, None)
        if stack is not None:
            await stack.aclose()
        if self.registry is not None and entry is not None:
            _, peer = entry
            if getattr(peer, "node_id", None):
                self.registry.nodes.pop(peer.node_id, None)
            if getattr(peer, "advertised_peer", None):
                self.registry.nodes.pop(str(peer.advertised_peer), None)
        self.storages.pop(i, None)
        self.clients.pop(i, None)
        self.miner_seen.pop(i, None)
        self.miner_stats.pop(i, None)
        self.shard_stats.pop(i, None)
        self.tip_history.pop(i, None)

    async def start_node(self, index: int):
        if index not in self.node_indices:
            raise KeyError(f"Unknown local node {index}")
        async with self.lock:
            self.error = None
            try:
                await self._start_one(index)
                self.publish({"refresh": True})
            except Exception:
                log.exception("Failed to start local peer %s", index)
                await self._stop_one(index)
                self.error = f"Не удалось запустить Node {index}. Проверьте порты, каталог данных и параметры genesis."

    async def stop_node(self, index: int):
        if index not in self.node_indices:
            raise KeyError(f"Unknown local node {index}")
        async with self.lock:
            await self._stop_one(index)
            if not self.nodes:
                self.error = None
            self.publish({"refresh": True})

    async def start(self):
        async with self.lock:
            if len(self.nodes) == len(self.node_indices):
                return
            self.error = None
            started = []
            try:
                for i in self.node_indices:
                    if i not in self.nodes:
                        await self._start_one(i)
                        started.append(i)
                self.publish({"refresh": True})
            except Exception:
                log.exception("Failed to start local peers")
                for i in reversed(started):
                    await self._stop_one(i)
                self.error = "Не удалось запустить узлы. Проверьте порты, каталог данных и параметры genesis."

    async def stop(self):
        async with self.lock:
            for i in list(self.node_stacks):
                await self._stop_one(i)
            self.nodes.clear()
            self.storages.clear()
            self.clients.clear()
            self.miner_seen.clear()
            self.miner_stats.clear()
            self.shard_stats.clear()
            self.tip_history.clear()
            self.publish({"refresh": True})
            self.error = None

    async def shard_details(self, index: int, *, block_limit: int = 32) -> dict:
        async with self.lock:
            storage = self.storages.get(index)
            if storage is None:
                raise KeyError(f"Local node {index} is not running")
            details = await storage.shard_details(block_limit=block_limit)
            node_shard_stats = self.shard_stats.get(index, {})
            for row in details["shards"]:
                stats = node_shard_stats.get(row["endpoint"], {})
                row["writes"] = stats.get("writes", 0)
                row["reads"] = stats.get("reads", 0)
                row["last_op"] = stats.get("last_op")
                row["last_height"] = stats.get("last_height")
                row["last_at"] = stats.get("last_at")
            return {
                "node": f"Node {index}",
                "index": index,
                "address": self.address(index),
                **details,
            }

    async def inspect_block(self, index: int, block_hash_hex: str) -> dict | None:
        async with self.lock:
            entry = self.nodes.get(index)
            storage = self.storages.get(index)
            if entry is None or storage is None:
                raise KeyError(f"Local node {index} is not running")
            store, _ = entry
            digest = bytes.fromhex(block_hash_hex)
            payload = await storage.read_block(digest, emit_activity=False)
            if payload is None:
                return None
            block = Block.from_bytes(payload)
            canonical = await store.canonical_hashes_at([block.header.height])
            is_main = canonical.get(block.header.height) == digest
            return {
                "node": f"Node {index}",
                "index": index,
                "hash": block.block_hash.hex(),
                "height": block.header.height,
                "prev_hash": block.header.prev_hash,
                "main": is_main,
                "size": len(payload),
                "transactions_count": len(block.transactions),
                "block": json.loads(payload),
            }

    async def snapshot(self):
        async with self.lock:
            nodes = []
            aliases = self.aliases()
            heights_by_index = {}
            sessions_by_index = {}
            for i in sorted(self.nodes):
                store, peer = self.nodes[i]
                genesis, height, tip = await store.canonical_summary()
                heights_by_index[i] = height
                sessions_by_index[i] = len(peer.sessions)
                connections = [
                    {
                        "address": aliases.get(
                            peer_id,
                            str(s.peer_address) if s.peer_address is not None else peer_id,
                        ),
                        "peer_id": peer_id,
                        "name": s.peer_name or None,
                        "outgoing": s.outgoing,
                        "height": s.remote_height,
                        "tip": s.remote_tip,
                        "synced": s.initialized,
                    }
                    for peer_id, s in peer.sessions.items()
                ]
                storage = self.storages.get(i)
                shard_rows = await storage.shard_summary() if storage is not None else []
                chain_blocks = await storage.chain_blocks(limit=64) if storage is not None else []
                node_shard_stats = self.shard_stats.get(i, {})
                for row in shard_rows:
                    stats = node_shard_stats.get(row["endpoint"], {})
                    row["writes"] = stats.get("writes", 0)
                    row["reads"] = stats.get("reads", 0)
                    row["last_op"] = stats.get("last_op")
                    row["last_height"] = stats.get("last_height")
                    row["last_at"] = stats.get("last_at")
                miner_active = time.monotonic() - self.miner_seen.get(i, -math.inf) < 60
                miner_info = {
                    "endpoint": f"{HOST}:{5300 + self.offset + i}",
                    "active": miner_active,
                    "templates": self.miner_stats.get(i, {}).get("templates", 0),
                    "submitted": self.miner_stats.get(i, {}).get("submitted", 0),
                    "last_height": self.miner_stats.get(i, {}).get("last_height"),
                    "last_at": self.miner_stats.get(i, {}).get("last_at"),
                }
                nodes.append(
                    {
                        "id": f"Node {i}",
                        "index": i,
                        "address": self.address(i),
                        "grpc": f"{HOST}:{5200 + self.offset + i}",
                        "mining": f"{HOST}:{5300 + self.offset + i}",
                        "miner_active": miner_active,
                        "miner": miner_info,
                        "shard": f"{HOST}:{5400 + self.offset + i}",
                        "shards": shard_rows,
                        "blocks": chain_blocks,
                        "fork_count": sum(1 for item in chain_blocks if not item["main"]),
                        "identity": peer.node_id,
                        "height": height,
                        "genesis": genesis.hex(),
                        "tip": tip.hex(),
                        "mempool": await store.pending_count(),
                        "chain_addresses": {
                            address: str(balance)
                            for address, balance in (await store.get_chain_addresses()).items()
                        },
                        "connections": connections,
                        "peers": sorted(map(str, peer.peers)),
                        "failures": {str(k): v for k, v in peer.failures.items()},
                    }
                )
            local_nodes = [
                {
                    "index": i,
                    "id": f"Node {i}",
                    "running": i in self.nodes,
                    "address": self.address(i) if self.offset is not None else None,
                    "grpc": f"{HOST}:{5200 + self.offset + i}" if self.offset is not None else None,
                    "mining": (
                        f"{HOST}:{5300 + self.offset + i}" if self.offset is not None else None
                    ),
                    "shard": (
                        f"{HOST}:{5400 + self.offset + i}" if self.offset is not None else None
                    ),
                    "height": heights_by_index.get(i),
                    "sessions": sessions_by_index.get(i, 0),
                }
                for i in self.node_indices
            ]
            return {
                "running": bool(self.nodes),
                "nodes": nodes,
                "local_nodes": local_nodes,
                "seeds": self.seeds,
                "error": self.error,
            }


def main():
    import uvicorn

    os.environ.setdefault("DEMO_LIVE_AUTO", "1")
    uvicorn.run(
        "obs.app:app",
        host=os.getenv("DEMO_HOST", HOST),
        port=int(os.getenv("DEMO_PORT", "8788")),
        loop="asyncio",
    )


if __name__ == "__main__":
    main()
