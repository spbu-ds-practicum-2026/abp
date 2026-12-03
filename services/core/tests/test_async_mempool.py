import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.block import GenesisBlock
from core.blockchain import Blockchain
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from core.validator import Validator


class AsyncMempoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = b"alice"
        self.address = hashlib.sha256(self.key).hexdigest()
        self.initial_id = "00" * 32
        initial = UTXOSet()
        initial.add(self.initial_id, 0, TxOutput(self.address, 10))
        self.chain = Blockchain(
            lambda key, message, signature: key == self.key and signature == b"ok",
            GenesisBlock(0), initial,
        )
        # Проверяем async-контракт отдельно от ещё не готовой сериализации SQLite.
        self.rows = {}

        def add(tx):
            row = SimpleNamespace(tx_id=tx.tx_id, transaction=tx)
            self.rows[tx.tx_id] = row
            return row

        self.pool = SimpleNamespace(
            get_all=AsyncMock(side_effect=lambda: tuple(self.rows.values())),
            get=AsyncMock(side_effect=self.rows.get),
            add=AsyncMock(side_effect=add),
            remove=AsyncMock(side_effect=lambda tx_id: self.rows.pop(tx_id, None) is not None),
        )
        self.validator = Validator(self.chain, self.pool)
        self.tx = Transaction(
            (TxInput(self.initial_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, 7), TxOutput(self.address, 3)),
        )

    async def test_accept_duplicate_and_conflict(self):
        self.assertIs(await self.validator.accept_transaction(self.tx), True)
        self.pool.add.assert_awaited_once_with(self.tx)
        self.assertIs(await self.validator.accept_transaction(self.tx), False)
        conflict = Transaction(self.tx.inputs, (TxOutput(self.address, 10),))
        with self.assertRaises(ValueError):
            await self.validator.accept_transaction(conflict)
        self.assertEqual(await self.validator.get_valid_transactions(), (self.tx,))
        self.assertIn((self.initial_id, 0), self.chain.utxo_set.outputs)

    async def test_invalid_signature_is_not_added(self):
        bad = Transaction((TxInput(self.initial_id, 0, self.key, b"bad"),), self.tx.outputs)
        with self.assertRaises(ValueError):
            await self.validator.accept_transaction(bad)
        self.pool.add.assert_not_awaited()

    async def test_revalidation_awaits_removal(self):
        await self.validator.accept_transaction(self.tx)
        self.chain.utxo_set.spend(self.initial_id, 0)
        await self.validator.revalidate_mempool()
        self.pool.remove.assert_awaited_once_with(self.tx.tx_id)
        self.assertEqual(self.rows, {})

    async def test_miner_reads_transactions_and_awaits_cleanup(self):
        await self.validator.accept_transaction(self.tx)
        block = await Miner().mine_next_block(self.validator, self.address)
        self.assertEqual(block.transactions[1:], (self.tx,))
        self.assertIs(self.chain.tip, block)
        self.pool.remove.assert_awaited_once_with(self.tx.tx_id)
        self.assertEqual(self.rows, {})
        self.assertEqual(sum(out.amount for out in self.chain.utxo_set.outputs.values()), 60)
