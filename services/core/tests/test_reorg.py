import hashlib
import unittest
from asyncio import Event, create_task, wait_for

from chain_fixtures import MemoryDatabase, NodeHarness, child_block
from core.block import GenesisBlock
from core.blockchain import ChainState, DetachedBlock, Fork, UnknownParentError
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet


class ReorganizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.genesis = GenesisBlock(0)
        self.alice_key = b"alice"
        self.alice = hashlib.sha256(self.alice_key).hexdigest()
        self.x_miner = hashlib.sha256(b"x-miner").hexdigest()
        self.y_miner = hashlib.sha256(b"y-miner").hexdigest()
        self.initial = UTXOSet()
        self.first_id = "00" * 32
        self.second_id = "11" * 32
        self.initial.add(self.first_id, 0, TxOutput(self.alice, 10))
        self.initial.add(self.second_id, 0, TxOutput(self.alice, 11))
        self.store = MemoryDatabase()
        self.chain = await self.make_node(self.store)
        self.validator = self.chain
        self.pool = self.chain.mempool

    async def make_node(self, store):
        chain = NodeHarness(lambda key, msg, sig: sig == b"ok", store)
        await chain.initialize(self.genesis, self.initial)
        return chain

    def spend(self, tx_id, amount, recipient=None):
        return Transaction(
            (TxInput(tx_id, 0, self.alice_key, b"ok"),),
            (TxOutput(recipient or self.alice, amount),),
        )

    def test_core_prepares_reorganization_from_explicit_inputs(self):
        x1 = child_block(self.genesis, self.x_miner, self.spend(self.first_id, 10))
        y1 = child_block(self.genesis, self.y_miner)
        y2 = child_block(y1, self.y_miner)
        core = self.chain.validator
        first = core.prepare_block(x1, ChainState(self.genesis, self.initial))
        state = ChainState(x1, first.utxos)
        old_outputs = state.utxos.outputs.copy()
        detached = (DetachedBlock(x1, first.undo_by_hash[x1.block_hash.hex()]),)
        fork = Fork(self.genesis, detached, (y1,))

        with self.assertRaises(UnknownParentError):
            core.prepare_block(y2, state)
        update = core.prepare_block(y2, state, fork=fork)
        self.assertEqual(update.expected_tip, x1.block_hash.hex())
        self.assertEqual(update.tip.block_hash, y2.block_hash)
        self.assertEqual(update.attached, (y1, y2))
        self.assertEqual(state.utxos.outputs, old_outputs)
        self.assertEqual(update.utxos.outputs[(self.first_id, 0)], TxOutput(self.alice, 10))

    async def test_equal_fork_and_recovery_of_parent_and_child(self):
        transfer = self.spend(self.first_id, 10)
        dependent = self.spend(transfer.tx_id, 10, self.x_miner)
        x1 = child_block(self.genesis, self.x_miner, transfer)
        y1 = child_block(self.genesis, self.y_miner)
        y2 = child_block(y1, self.y_miner)

        await self.validator.accept_block(x1)
        await self.validator.accept_transaction(dependent)
        self.assertTrue(await self.validator.accept_block(y1))
        self.assertFalse(await self.validator.accept_block(y1))
        self.assertEqual((await self.chain.get_block(1)).block_hash, x1.block_hash)
        self.assertIn(y1.block_hash.hex(), self.store.bodies)
        self.assertEqual(self.pool.snapshot().transactions, (dependent,))

        self.assertTrue(await self.validator.accept_block(y2))
        self.assertEqual((await self.chain.get_block(2)).block_hash, y2.block_hash)
        self.assertEqual(self.pool.snapshot().transactions, (transfer, dependent))
        self.assertNotIn(transfer.tx_id, self.store.tx_index)
        self.assertNotIn((x1.transactions[0].tx_id, 0), self.store.utxos.outputs)
        y3 = child_block(y2, self.y_miner, transfer, dependent)
        self.assertTrue(await self.validator.accept_block(y3))
        self.assertEqual(self.pool.snapshot().transactions, ())
        self.assertIn(transfer.tx_id, self.store.tx_index)

    async def test_unknown_parent_and_invalid_candidate_leave_state_unchanged(self):
        x1 = child_block(self.genesis, self.x_miner)
        y1 = child_block(self.genesis, self.y_miner)
        y2 = child_block(y1, self.y_miner, self.spend("ab" * 32, 10))
        await self.validator.accept_block(x1)
        initial = await self.chain.load_state()
        index = self.store.tx_index.copy()

        with self.assertRaises(UnknownParentError) as error:
            await self.validator.accept_block(y2)
        self.assertEqual(error.exception.parent_hash, y1.block_hash.hex())
        await self.validator.accept_block(y1)
        with self.assertRaisesRegex(ValueError, "неизвестный или потраченный"):
            await self.validator.accept_block(y2)

        state = await self.chain.load_state()
        self.assertEqual(state.tip.block_hash, initial.tip.block_hash)
        self.assertEqual(state.utxos.outputs, initial.utxos.outputs)
        self.assertEqual(self.store.tx_index, index)
        self.assertNotIn(y2.block_hash.hex(), self.store.bodies)
        self.assertEqual(self.pool.snapshot().transactions, ())

    async def test_switch_from_three_blocks_to_four_matches_replaying_winner(self):
        losing = self.spend(self.first_id, 10, self.x_miner)
        winning = self.spend(self.first_id, 10, self.y_miner)
        x1 = child_block(self.genesis, self.x_miner, losing)
        x2 = child_block(x1, self.x_miner)
        x3 = child_block(x2, self.x_miner)
        y1 = child_block(self.genesis, self.y_miner, winning)
        y2 = child_block(y1, self.y_miner)
        y3 = child_block(y2, self.y_miner)
        y4 = child_block(y3, self.y_miner)

        for block in (x1, x2, x3, y1, y2, y3):
            await self.validator.accept_block(block)
        self.assertEqual(self.store.tip_hash, x3.block_hash.hex())
        self.assertIn(losing.tx_id, self.store.tx_index)
        await self.validator.accept_block(y4)

        replay_store = MemoryDatabase()
        replay = await self.make_node(replay_store)
        for block in (y1, y2, y3, y4):
            await replay.accept_block(block)
        self.assertEqual(self.store.tip_hash, y4.block_hash.hex())
        initial_amount = sum(output.amount for output in self.initial.outputs.values())
        self.assertEqual(
            sum(output.amount for output in self.store.utxos.outputs.values()),
            initial_amount + y4.header.height * self.chain.block_reward,
        )
        self.assertEqual(self.store.utxos.outputs, replay_store.utxos.outputs)
        self.assertEqual(self.store.tx_index, replay_store.tx_index)
        self.assertEqual(self.store.main, replay_store.main)
        self.assertIn(losing.tx_id, self.pool.snapshot().rejected)
        self.assertNotIn(losing.tx_id, self.store.tx_index)
        for block in (x1, x2, x3):
            self.assertNotIn((block.transactions[0].tx_id, 0), self.store.utxos.outputs)
            self.assertIn(block.block_hash.hex(), self.store.bodies)

    async def test_body_saved_before_commit_failure_can_be_retried_after_restart(self):
        x1 = child_block(self.genesis, self.x_miner)
        y1 = child_block(self.genesis, self.y_miner)
        y2 = child_block(y1, self.y_miner)
        await self.validator.accept_block(x1)
        await self.validator.accept_block(y1)
        before = await self.chain.load_state()
        self.store.fail_commit = True
        with self.assertRaises(OSError):
            await self.validator.accept_block(y2)
        self.assertIn(y2.block_hash.hex(), self.store.bodies)
        state = await self.chain.load_state()
        self.assertEqual(state.tip.block_hash, before.tip.block_hash)
        self.assertEqual(state.utxos.outputs, before.utxos.outputs)

        self.store.fail_commit = False
        restarted = await self.make_node(self.store)
        self.assertTrue(await restarted.accept_block(y2))
        self.assertFalse(await restarted.accept_block(y2))
        self.assertEqual(self.store.tip_hash, y2.block_hash.hex())
        self.assertEqual(self.store.commits, 2)

    async def test_transactions_still_accepted_during_body_write_and_revalidated(self):
        started = Event()
        resume = Event()
        save = self.store.save_block

        async def blocked_save(block):
            started.set()
            await resume.wait()
            await save(block)

        self.store.save_block = blocked_save
        confirmed = self.spend(self.first_id, 10, self.y_miner)
        conflicting = self.spend(self.first_id, 10, self.x_miner)
        independent = self.spend(self.second_id, 11)
        block = child_block(self.genesis, self.y_miner, confirmed)
        task = create_task(self.validator.accept_block(block))
        try:
            await wait_for(started.wait(), 1)
            self.assertEqual(self.store.tip_hash, self.genesis.block_hash.hex())
            self.assertTrue(await wait_for(self.validator.accept_transaction(conflicting), 1))
            self.assertTrue(await wait_for(self.validator.accept_transaction(independent), 1))
        finally:
            resume.set()
            await task
        self.assertEqual(self.pool.snapshot().transactions, (independent,))
        self.assertIn(conflicting.tx_id, self.pool.snapshot().rejected)

    async def test_failed_body_write_keeps_previous_branch_and_mempool(self):
        x1 = child_block(self.genesis, self.x_miner)
        y1 = child_block(self.genesis, self.y_miner)
        y2 = child_block(y1, self.y_miner, self.spend(self.first_id, 10, self.y_miner))
        pending = self.spend(self.first_id, 10, self.x_miner)
        await self.validator.accept_block(x1)
        await self.validator.accept_block(y1)
        await self.validator.accept_transaction(pending)
        before = await self.chain.load_state()
        index = self.store.tx_index.copy()
        save = self.store.save_block

        async def failed_save(block):
            raise OSError("Сегмент недоступен")

        self.store.save_block = failed_save
        with self.assertRaises(OSError):
            await self.validator.accept_block(y2)
        after = await self.chain.load_state()
        self.assertEqual(after.tip.block_hash, before.tip.block_hash)
        self.assertEqual(after.utxos.outputs, before.utxos.outputs)
        self.assertEqual(self.store.tx_index, index)
        self.assertEqual(self.pool.snapshot().transactions, (pending,))
        self.assertNotIn(y2.block_hash.hex(), self.store.bodies)

        self.store.save_block = save
        self.assertTrue(await self.validator.accept_block(y2))
        self.assertFalse(await self.validator.accept_block(y2))
        self.assertEqual(self.store.tip_hash, y2.block_hash.hex())
        self.assertIn(pending.tx_id, self.pool.snapshot().rejected)

    async def test_mined_block_is_rejected_if_tip_changed(self):
        x1 = child_block(self.genesis, self.x_miner)
        y1 = child_block(self.genesis, self.y_miner)
        await self.validator.accept_block(x1)
        with self.assertRaisesRegex(ValueError, "изменилась во время майнинга"):
            await self.validator.accept_block(y1, expected_tip=self.genesis.block_hash.hex())
        self.assertNotIn(y1.block_hash.hex(), self.store.bodies)
