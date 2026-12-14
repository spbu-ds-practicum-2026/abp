import hashlib
import json
import unittest
from asyncio import gather
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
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

    async def test_peer_accepts_encoded_block_once(self):
        peer_chain = Blockchain(
            self.chain.verify_signature, self.chain.get_block(0), self.chain.utxo_set
        )
        peer_mempool = SimpleNamespace(get_all=AsyncMock(return_value=()), remove=AsyncMock())
        peer_validator = Validator(peer_chain, peer_mempool)

        await self.validator.accept_transaction(self.tx)
        mined_block = await Miner().mine_next_block(self.validator, self.address)
        payload = mined_block.to_bytes()
        received_block = Block.from_bytes(payload)

        self.assertEqual(received_block.to_bytes(), payload)
        self.assertEqual(received_block.transactions, mined_block.transactions)
        results = await gather(
            peer_validator.accept_block(received_block),
            peer_validator.accept_block(Block.from_bytes(payload)),
        )
        self.assertCountEqual(results, [True, False])
        self.assertEqual(peer_chain.tip.block_hash, mined_block.block_hash)
        self.assertEqual(peer_chain.utxo_set.outputs, self.chain.utxo_set.outputs)
        peer_mempool.remove.assert_awaited_once_with(self.tx.tx_id)

    async def test_peer_rejects_bad_proof_without_updating_state(self):
        genesis = GenesisBlock(8)
        chain = Blockchain(self.chain.verify_signature, genesis, self.chain.utxo_set)
        validator = Validator(chain, self.pool)
        reward = Transaction((), (TxOutput(self.address, chain.block_reward),), 1)
        transactions = (reward, self.tx)
        block = Block(
            BlockHeader(1, genesis.block_hash.hex(), calculate_merkle_root(transactions), 1, 8, 0),
            transactions,
        )
        while block.has_valid_proof():
            block.header.nonce += 1

        with self.assertRaisesRegex(ValueError, "Proof of Work"):
            await validator.accept_block(Block.from_bytes(block.to_bytes()))
        self.assertIs(chain.tip, genesis)
        self.assertEqual(chain.utxo_set.outputs, self.chain.utxo_set.outputs)
        self.pool.remove.assert_not_awaited()

    async def test_block_decoder_rejects_invalid_fields(self):
        await self.validator.accept_transaction(self.tx)
        block = await Miner().mine_next_block(self.validator, self.address)
        data = json.loads(block.to_bytes())

        for field, value in (("nonce", True), ("difficulty_bits", "0"), ("tx_root", "0" * 64)):
            with self.subTest(field=field):
                header = {**data["header"], field: value}
                with self.assertRaises(ValueError):
                    Block.from_bytes(json.dumps({**data, "header": header}).encode())

        data["transactions"][1]["inputs"][0]["signature"] = "not-hex"
        with self.assertRaisesRegex(ValueError, "hex"):
            Block.from_bytes(json.dumps(data).encode())
