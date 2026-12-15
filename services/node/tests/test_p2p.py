import asyncio
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from core.block import Block, calculate_merkle_root
from core.miner import Miner
from core.transaction import Transaction, TxOutput
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dishka import make_async_container
from node.config import NodeConfig
from node.di import NodeProvider
from node.p2p.service import P2PService
from node.store import NodeStore
from shard.service import shard_server


class P2PTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw()
        genesis = self.root / "genesis.json"
        genesis.write_text(json.dumps({hashlib.sha256(self.public).hexdigest(): 100}))
        self.genesis = str(genesis)

    async def node(self, name, genesis=None):
        shard = f"unix:{self.root / (name + '.sock')}"
        allocation = self.root / (name + ".json")
        allocation.write_text(
            json.dumps({"range_size": 4, "segment_size": 2, "shard_endpoints": [shard]})
        )
        await self.enterAsyncContext(shard_server(self.root / (name + "-shard.db"), shard))
        cfg = NodeConfig(
            database_path=str(self.root / (name + ".db")),
            allocation_file=str(allocation),
            local_shard_port=0,
            genesis_file=genesis or self.genesis,
            genesis_difficulty_bits=0,
        )
        container = await self.enterAsyncContext(make_async_container(NodeProvider(cfg)))
        store = await container.get(NodeStore)
        peer = P2PService(store, "127.0.0.1", 0, "", "", interval=0.05)
        await peer.start()
        self.addAsyncCleanup(peer.close)
        peer.advertise = f"127.0.0.1:{peer.server.sockets[0].getsockname()[1]}"
        return store, peer

    async def until(self, condition):
        async with asyncio.timeout(8):
            while not await condition():
                await asyncio.sleep(0.05)

    async def test_propagation_and_fork_recovery(self):
        a, pa = await self.node("a")
        b, pb = await self.node("b")
        c, pc = await self.node("c")
        pb.peers.add(pa.advertise)
        pc.peers.add(pb.advertise)
        unsigned = await a.prepare_transaction(self.public, "ab" * 32, 20)
        signature = self.key.sign(unsigned.signing_bytes())
        tx = replace(
            unsigned, inputs=tuple(replace(i, signature=signature) for i in unsigned.inputs)
        )
        await a.submit_transaction(tx)

        async def tx_arrived():
            return any(t.tx_id == tx.tx_id for t in await c.pending_transactions())

        await self.until(tx_arrived)
        block = Miner().build_next_block(await c.get_tip_block(), (tx,), "cd" * 32)
        self.assertTrue(await c.submit_mined_block(block))

        async def block_arrived():
            return (await a.get_tip_header()).block_hash == block.block_hash

        await self.until(block_arrived)
        self.assertEqual((await b.get_balance(bytes.fromhex("ab" * 32)))[0], 20)

    async def test_rejects_other_genesis(self):
        a, pa = await self.node("a")
        other = self.root / "other.json"
        other.write_text("{}")
        b, pb = await self.node("b", str(other))
        pb.peers.add(pa.advertise)
        block = Miner().build_next_block(await a.get_tip_block(), (), "cd" * 32)
        await a.submit_mined_block(block)
        await asyncio.sleep(0.3)
        self.assertEqual((await b.get_tip_header()).height, 0)
        self.assertNotIn(pb.advertise, pa.peers)

    async def test_partition_reorganizes_to_longer_branch(self):
        a, pa = await self.node("a")
        b, pb = await self.node("b")
        a_block = Miner().build_next_block(await a.get_tip_block(), (), "aa" * 32)
        b_block = Miner().build_next_block(await b.get_tip_block(), (), "bb" * 32)
        await a.submit_mined_block(a_block)
        await b.submit_mined_block(b_block)
        b_next = Miner().build_next_block(b_block, (), "bb" * 32)
        await b.submit_mined_block(b_next)
        pb.peers.add(pa.advertise)

        async def converged():
            return (await a.get_tip_header()).block_hash == b_next.block_hash

        await self.until(converged)
        self.assertEqual((await a.get_balance(bytes.fromhex("aa" * 32)))[0], 0)
        self.assertEqual((await a.get_balance(bytes.fromhex("bb" * 32)))[0], 100)

    async def test_invalid_peer_block_is_not_stored(self):
        store, _ = await self.node("a")
        block = Miner().build_next_block(await store.get_tip_block(), (), "aa" * 32)
        transactions = (Transaction((), (TxOutput("aa" * 32, 51),), coinbase_height=1),)
        block = Block(
            replace(block.header, tx_root=calculate_merkle_root(transactions)), transactions
        )
        with self.assertRaises(ValueError):
            await store.accept_peer_block(block)
        self.assertIsNone(await store.read_block(block.block_hash))
