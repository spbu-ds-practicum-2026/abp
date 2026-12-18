import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import grpc
from core.miner import Miner
from node.allocation import AllocationConfig
from node.storage.blocks import BlockStorage
from node.store import NodeStore
from shard.service import shard_server


class BlockRetryTest(unittest.IsolatedAsyncioTestCase):
    async def check_recovery(self, restart):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        a, b = (f"unix:{root / name}" for name in ("a.sock", "b.sock"))
        config = AllocationConfig(4, 2, (a, b))
        primary = await self.enterAsyncContext(shard_server(root / "a.db", a))
        await self.enterAsyncContext(shard_server(root / "b.db", b))

        async def open_node():
            storage = await self.enterAsyncContext(
                BlockStorage(root / "node.db").open(allocation=config)
            )
            store = NodeStore(storage)
            self.addAsyncCleanup(store.close)
            await store.initialize(0, None)
            return store

        store = await open_node()
        miner = Miner()
        address = "ab" * 32
        for _ in range(3):
            block = miner.build_next_block(await store.get_tip_block(), (), address)
            self.assertTrue(await store.submit_mined_block(block))
        candidate = miner.build_next_block(block, (), address)
        await primary.stop(0)
        with self.assertRaises(grpc.aio.AioRpcError):
            await store.accept_peer_block(candidate)
        self.assertTrue(await store.pending_write())
        self.assertEqual((await store.canonical_summary())[2], block.block_hash)
        self.assertEqual(await store.get_balance(bytes.fromhex(address)), (150, 3))
        if restart:
            await store.close()
            store = await open_node()
        commits = []
        self.addCleanup(store.subscribe(commits.append))
        await self.enterAsyncContext(shard_server(root / "a.db", a))
        async with asyncio.timeout(12):
            while await store.pending_write():
                await asyncio.sleep(0.05)
        self.assertTrue(await store.submit_mined_block(candidate))
        self.assertFalse(await store.submit_mined_block(block))
        self.assertEqual([item.block_hash for item in commits], [candidate.block_hash])
        self.assertEqual((await store.canonical_summary())[2], candidate.block_hash)
        self.assertEqual(await store.get_balance(bytes.fromhex(address)), (200, 4))
        with closing(sqlite3.connect(root / "a.db")) as db:
            self.assertEqual(
                db.execute("SELECT payload FROM blocks WHERE height=4").fetchall(),
                [(candidate.to_bytes(),)],
            )

    async def test_automatic_retry(self):
        await self.check_recovery(False)

    async def test_automatic_retry_after_restart(self):
        await self.check_recovery(True)
