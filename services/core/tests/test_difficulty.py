import unittest
from dataclasses import replace
from unittest.mock import patch

from core.block import Block, GenesisBlock
from core.blockchain import Blockchain, ChainState
from core.difficulty import MAX_WORK, SCALE, retarget
from core.miner import Miner
from core.transaction import UTXOSet


class DifficultyTests(unittest.TestCase):
    def test_spacing_and_limits(self):
        work = SCALE << 20
        self.assertEqual(retarget(work, 5), work)
        self.assertGreater(retarget(work, 1), work)
        self.assertLess(retarget(work, 12), work)
        self.assertEqual(retarget(work, 10_000), work // 2)
        self.assertEqual(retarget(MAX_WORK, 0), MAX_WORK)
        self.assertEqual(retarget(SCALE, 100), SCALE)

    def test_legacy_transition_and_validation(self):
        chain = Blockchain(lambda *_: True)
        state = ChainState(GenesisBlock(4), UTXOSet())
        miner = Miner()
        for timestamp in (100, 102, 107, 130):
            with patch("core.miner.time", return_value=timestamp):
                block = miner.build_next_block(state.tip, (), "ab" * 32)
            miner.mine(block)
            self.assertEqual(Block.from_bytes(block.to_bytes()).header, block.header)
            for change in (
                {"work": block.header.work + 1},
                {"elapsed": -1},
                {"timestamp": 10**12, "elapsed": state.tip.header.next_elapsed(10**12)},
            ):
                with self.assertRaises(ValueError):
                    chain.prepare_block(
                        Block(replace(block.header, **change), block.transactions), state
                    )
            if state.tip.header.version == 2:
                with self.assertRaisesRegex(ValueError, "версия"):
                    chain.prepare_block(
                        Block(replace(block.header, version=1), block.transactions), state
                    )
            update = chain.prepare_block(block, state)
            state = ChainState(block, update.utxos)
        self.assertGreater(state.tip.header.work, SCALE << 4)
        self.assertLess(state.tip.header.next_work(), state.tip.header.work)
