"""An ephemeral PMWallet network. Only the scheduler and fault gates are test-specific."""

import asyncio
import hashlib
import json
import sqlite3
import tempfile
from contextlib import AsyncExitStack, closing
from pathlib import Path

import grpc
from core.block import Block
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from node.allocation import AllocationConfig
from node.grpc.generated.pmwallet import v1 as rpc
from node.grpc.generated.pmwallet.mining import v1 as mining
from node.grpc.mining_service import MiningService
from node.grpc.server import NodeGrpcServer
from node.grpc.service import NodeService
from node.p2p.service import P2PService, receive, send
from node.storage.blocks import BlockStorage
from node.storage.mempool import pending_ids
from node.store import NodeStore
from shard.service import shard_server


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class Gateway(NodeService):
    drop = False
    silent = False

    async def submit_transaction(self, message):
        result = await super().submit_transaction(message)
        if self.drop:
            self.drop = False
            await asyncio.Future()  # client deadline cancels this stream after acceptance
        return result

    async def prepare_transaction(self, message):
        if self.silent:
            await asyncio.Future()
        return await super().prepare_transaction(message)


class ControlledPeer(P2PService):
    async def _run(self):
        # The scenario owns the outgoing schedule, including network partitions.
        await asyncio.Future()


class Session:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.lock = asyncio.Lock()
        self.task = asyncio.create_task(self.keepalive())

    async def request(self, **message):
        async with self.lock:
            await send(self.writer, message)
            return await receive(self.reader)

    async def keepalive(self):
        # Production receive() has a 10 s deadline. Keep sessions open during pauses.
        while True:
            await asyncio.sleep(4)
            await self.request(type="peers")

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.writer.close()
        await self.writer.wait_closed()


class Node:
    def __init__(self, root, name):
        self.name = name
        self.path = root / name
        self.shards = {}
        self.endpoints = {s: f"unix:{self.path}{s}.sock" for s in "AB"}

    async def shard(self, s, online):
        if online:
            stack = self.shards[s] = AsyncExitStack()
            await stack.enter_async_context(
                shard_server(Path(f"{self.path}{s}"), self.endpoints[s])
            )
        else:
            await self.shards.pop(s).aclose()

    async def start(self, genesis):
        stack = self.stack = AsyncExitStack()
        allocation = AllocationConfig(4, 2, tuple(self.endpoints.values()))
        self.storage = await stack.enter_async_context(
            BlockStorage(self.path).open(allocation=allocation)
        )
        self.store = NodeStore(self.storage)
        stack.push_async_callback(self.store.close)
        await self.store.initialize(8, str(genesis))
        self.peer = ControlledPeer(self.store, "127.0.0.1", 0, None)
        await self.peer.start()
        stack.push_async_callback(self.peer.close)
        self.port = self.peer.server.sockets[0].getsockname()[1]
        self.gateway = Gateway(self.store)
        server = NodeGrpcServer([self.gateway, MiningService(self.store)])
        await server.start("127.0.0.1", 0)
        stack.push_async_callback(server.wait_closed)
        stack.callback(server.close)
        port = server._server.sockets[0].getsockname()[1]
        self.grpc_port = port
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        stack.push_async_callback(channel.close)
        self.client = rpc.NodeServiceStub(channel)
        self.mining = mining.MiningServiceStub(channel)

    async def close(self):
        if hasattr(self, "stack"):
            await self.stack.aclose()
        for stack in self.shards.values():
            await stack.aclose()

    def snapshot(self, addresses, transfers):
        with closing(sqlite3.connect(self.path)) as db:
            canonical = dict(
                db.execute("SELECT height,block_hash FROM canonical_blocks ORDER BY height")
            )
            pool = pending_ids(self.storage.engine)
            rejected = {r[0].hex() for r in db.execute("SELECT tx_id FROM rejected_transactions")}
            index = {
                tx.hex(): h
                for tx, h in db.execute("SELECT tx_id,block_height FROM canonical_transactions")
            }
            outputs = [
                (tx.hex(), i, a.hex(), int.from_bytes(v))
                for tx, i, a, v in db.execute(
                    "SELECT tx_id,output_index,recipient,amount FROM utxos ORDER BY tx_id,output_index"
                )
            ]
        height = max(canonical)
        balances = {
            k: sum(v for _, _, a, v in outputs if a == addr) for k, addr in addresses.items()
        }
        rows = []
        rewards = genesis = 0
        for s in "AB":
            with closing(sqlite3.connect(f"{self.path}{s}")) as db:
                for h, digest, payload in db.execute(
                    "SELECT height,block_hash,payload FROM blocks"
                ):
                    main = canonical.get(h) == digest
                    block = Block.from_bytes(payload)
                    check(block.block_hash == digest, "Хеш тела не совпадает с ключом шарда")
                    if main and h:
                        rewards += block.transactions[0].outputs[0].amount
                    elif main:
                        genesis = sum(o.amount for o in block.initial_utxos.outputs.values())
                    rows.append(
                        {
                            "h": h,
                            "hash": digest.hex(),
                            "prev": block.header.prev_hash,
                            "nonce": block.header.nonce,
                            "shard": s,
                            "main": main,
                            "tx": [t.tx_id for t in block.transactions],
                            "segment": f"{h // 2 * 2}–{h // 2 * 2 + 1}",
                        }
                    )
        rows.sort(key=lambda b: b["h"])
        statuses = {}
        for label, t in transfers.items():
            key = t.tx_id
            hits = [r["h"] for r in rows if r["main"] for tx in r["tx"] if tx == key]
            count = height - index[key] + 1 if key in index else 0
            status = (
                "FINALIZED"
                if count >= 3
                else "CONFIRMED"
                if count
                else "PENDING"
                if key in pool
                else "REJECTED"
                if key in rejected
                else "NOT_FOUND"
            )
            statuses[label] = {"id": key, "hits": hits, "count": count, "status": status}
        return {
            "height": height,
            "hash": canonical[height].hex(),
            "balances": balances,
            "pool": pool,
            "blocks": rows,
            "tx": statuses,
            "genesis": genesis,
            "rewards": rewards,
            "total": sum(r[3] for r in outputs),
            "outputs": outputs,
            "index": index,
            "online": list(self.shards),
        }


class Network:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pm-", dir="/tmp")
        self.root = Path(self.temp.name)
        self.keys = {a: Ed25519PrivateKey.generate() for a in ("A", "B", "C", "M1", "M2")}
        self.public = {a: k.public_key().public_bytes_raw() for a, k in self.keys.items()}
        self.addresses = {a: hashlib.sha256(p).hexdigest() for a, p in self.public.items()}
        self.genesis = self.root / "genesis.json"
        self.genesis.write_text(json.dumps({self.addresses["A"]: 1000}))
        self.nodes = {}
        self.links = {}
        self.tx = {}

    async def add(self, name, foreign=False):
        node = self.nodes[name] = Node(self.root, name)
        for s in "AB":
            await node.shard(s, True)
        genesis = self.genesis
        if foreign:
            genesis = self.root / "foreign.json"
            genesis.write_text("{}")
        await node.start(genesis)

    async def connect(self, dst, src):
        # The receiving node initiates the pull.
        local = self.nodes[dst].peer
        reader, writer = await asyncio.open_connection("127.0.0.1", self.nodes[src].port)
        session = Session(reader, writer)
        try:
            hello = await local._hello()
            answer = await session.request(**hello)
            await local._check_peer_hello(answer, hello["genesis"])
        except BaseException:
            await session.close()
            raise
        self.links[dst, src] = session
        return answer

    async def partition(self, name=None):
        for pair in list(self.links):
            if name is None or name in pair:
                await self.links.pop(pair).close()

    async def mesh(self):
        for a in self.nodes:
            for b in self.nodes:
                if a != b and (a, b) not in self.links:
                    await self.connect(a, b)

    async def close(self):
        await self.partition()
        for node in self.nodes.values():
            await node.close()
        self.temp.cleanup()

    def snapshot(self):
        return {
            "nodes": {n: x.snapshot(self.addresses, self.tx) for n, x in self.nodes.items()},
            "links": list(self.links),
            "addresses": self.addresses,
            "transfers": {k: json.loads(t.to_bytes()) for k, t in self.tx.items()},
        }
