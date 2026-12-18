import asyncio
import unittest
from unittest.mock import patch

from core.block import GenesisBlock
from core.miner import Miner
from miner.config import MinerConfig
from miner.grpc.generated.pmwallet.mining.v1 import (
    GetBlockTemplateResponse,
    SubmitMinedBlockResponse,
    WaitForTipResponse,
)
from miner.service import MinerRunner

ADDRESS = "ab" * 32


class FakeNode:
    def __init__(self, *, notify_on_submit: bool = True) -> None:
        self.template = Miner().build_next_block(GenesisBlock(difficulty_bits=0), (), ADDRESS)
        self.submitted = False
        self.notify_on_submit = notify_on_submit
        self.wait_cancelled = False
        self.tip_changed = asyncio.Event()

    async def get_block_template(self, _request):
        return GetBlockTemplateResponse(block=self.template.to_bytes())

    async def wait_for_tip(self, _request):
        try:
            await self.tip_changed.wait()
        except asyncio.CancelledError:
            self.wait_cancelled = True
            raise
        return WaitForTipResponse(tip_hash=b"x" * 32)

    async def submit_mined_block(self, _request):
        self.submitted = True
        if self.notify_on_submit:
            self.tip_changed.set()
        return SubmitMinedBlockResponse(canonical=True)


class MinerRunnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_submits_found_block(self) -> None:
        node = FakeNode()
        result = await MinerRunner(MinerConfig(ADDRESS)).mine_once(node)
        self.assertTrue(result)
        self.assertTrue(node.submitted)
        self.assertFalse(node.wait_cancelled)

    async def test_cancels_watcher_if_tip_never_notifies(self) -> None:
        node = FakeNode(notify_on_submit=False)
        with patch("miner.service.WATCHER_DRAIN_TIMEOUT", 0.05):
            result = await MinerRunner(MinerConfig(ADDRESS)).mine_once(node)
        self.assertTrue(result)
        self.assertTrue(node.submitted)
        self.assertTrue(node.wait_cancelled)

    async def test_stops_old_candidate_when_tip_changes(self) -> None:
        node = FakeNode()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def wait_for_stop(_miner, _block, stop):
            loop.call_soon_threadsafe(started.set)
            stop.wait()
            return False

        with patch.object(Miner, "mine", wait_for_stop):
            task = asyncio.create_task(MinerRunner(MinerConfig(ADDRESS)).mine_once(node))
            await asyncio.wait_for(started.wait(), 5)
            node.tip_changed.set()
            self.assertFalse(await asyncio.wait_for(task, 5))
        self.assertFalse(node.submitted)
