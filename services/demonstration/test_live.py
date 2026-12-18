import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.miner import Miner
from dishka import make_async_container
from node.allocation import AllocationConfig
from node.config import NodeConfig
from node.di import NodeProvider
from node.p2p.address import PeerAddress
from node.p2p.service import P2PService
from node.store import NodeStore
from shard.service import shard_server

from .live import LiveNetwork


class TestLive(unittest.IsolatedAsyncioTestCase):
    async def test_external_peer_and_two_local_nodes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        endpoint = f"unix:{root}/global.sock"
        await self.enterAsyncContext(shard_server(root / "global-shard.db", endpoint))
        cfg = NodeConfig(
            database_path=str(root / "global.db"),
            local_shard_port=0,
            allocation=AllocationConfig(4, 2, (endpoint,)),
            genesis_difficulty_bits=0,
        )
        container = await self.enterAsyncContext(make_async_container(NodeProvider(cfg)))
        store = await container.get(NodeStore)
        external = P2PService(store, "127.0.0.1", 0, None, interval=0.1)
        await external.start()
        self.addAsyncCleanup(external.close)
        addr = PeerAddress("127.0.0.1", external.server.sockets[0].getsockname()[1])
        external.advertised_peer = addr
        self.enterContext(
            patch.dict(os.environ, DEMO_P2P_SEEDS=str(addr), DEMO_GENESIS_DIFFICULTY_BITS="0")
        )
        live = LiveNetwork(root / "live")
        self.addAsyncCleanup(live.stop)
        await live.start()
        self.assertIsNone(live.error)
        await live.start()

        async def converge(height):
            async with asyncio.timeout(12):
                while True:
                    state = await live.snapshot()
                    if len(external.sessions) == 2 and all(
                        len(n["connections"]) == 2
                        and n["height"] == height
                        and any(
                            c["address"] == str(addr) and c["height"] == height
                            for c in n["connections"]
                        )
                        for n in state["nodes"]
                    ):
                        break
                    await asyncio.sleep(0.05)
            self.assertEqual(
                {n["tip"] for n in state["nodes"]},
                {(await store.get_tip_header()).block_hash.hex()},
            )

        await converge(0)
        self.assertFalse(external.peers)
        first = Miner().build_next_block(await store.get_tip_block(), (), "ab" * 32)
        await store.submit_mined_block(first)
        await converge(1)
        second = Miner().build_next_block(first, (), "cd" * 32)
        await live.nodes[1][0].submit_mined_block(second)
        await converge(2)
        await live.stop()
        self.assertFalse((await live.snapshot())["running"])
        async with asyncio.timeout(5):
            while external.sessions:
                await asyncio.sleep(0.05)
        await live.start()
        self.assertIsNone(live.error)
        await converge(2)
