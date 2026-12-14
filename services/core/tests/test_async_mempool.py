import hashlib
import json
import unittest
from asyncio import gather

from chain_fixtures import MemoryDatabase, MemoryMempool, NodeHarness, child_block
from core.block import Block, GenesisBlock
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet


class AsyncMempoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = b"alice"
        self.address = hashlib.sha256(self.key).hexdigest()
        self.initial_id = "00" * 32
        self.initial = UTXOSet()
        self.initial.add(self.initial_id, 0, TxOutput(self.address, 10))
        self.store = MemoryDatabase()
        self.chain = await self.make_chain(self.store, GenesisBlock(0))
        self.pool = MemoryMempool()
        self.chain.mempool = self.pool
        self.validator = self.chain
        self.tx = Transaction(
            (TxInput(self.initial_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, 7), TxOutput(self.address, 3)),
        )

    async def make_chain(self, store, genesis):
        chain = NodeHarness(
            lambda key, message, signature: key == self.key and signature == b"ok", store
        )
        await chain.initialize(genesis, self.initial)
        return chain

    async def test_accept_duplicate_and_conflict(self):
        self.assertIs(await self.validator.accept_transaction(self.tx), True)
        self.assertEqual(self.pool.snapshot().transactions, (self.tx,))
        self.assertIs(await self.validator.accept_transaction(self.tx), False)
        conflict = Transaction(self.tx.inputs, (TxOutput(self.address, 10),))
        with self.assertRaises(ValueError):
            await self.validator.accept_transaction(conflict)
        self.assertEqual(await self.validator.get_valid_transactions(), (self.tx,))
        self.assertIn((self.initial_id, 0), (await self.chain.load_state()).utxos.outputs)

    async def test_invalid_signature_is_not_added(self):
        bad = Transaction((TxInput(self.initial_id, 0, self.key, b"bad"),), self.tx.outputs)
        with self.assertRaises(ValueError):
            await self.validator.accept_transaction(bad)
        self.assertEqual(self.pool.snapshot().transactions, ())

    async def test_revalidation_removes_a_transaction_with_spent_inputs(self):
        await self.validator.accept_transaction(self.tx)
        self.store.utxos.spend(self.initial_id, 0)
        await self.validator.revalidate_mempool()
        self.assertEqual(self.pool.snapshot().transactions, ())
        self.assertIn(self.tx.tx_id, self.pool.snapshot().rejected)

    async def test_miner_reads_transactions_and_updates_mempool(self):
        await self.validator.accept_transaction(self.tx)
        block = await self.validator.mine_next_block(Miner(), self.address)
        self.assertEqual(block.transactions[1:], (self.tx,))
        state = await self.chain.load_state()
        self.assertEqual(state.tip.block_hash, block.block_hash)
        self.assertEqual(self.pool.snapshot().transactions, ())
        self.assertEqual(sum(out.amount for out in state.utxos.outputs.values()), 60)

    async def test_peer_accepts_encoded_block_once(self):
        peer_chain = await self.make_chain(MemoryDatabase(), await self.chain.get_block(0))
        peer_pool = MemoryMempool()
        peer_chain.mempool = peer_pool
        peer_validator = peer_chain

        await self.validator.accept_transaction(self.tx)
        await peer_validator.accept_transaction(self.tx)
        mined_block = await self.validator.mine_next_block(Miner(), self.address)
        payload = mined_block.to_bytes()
        received_block = Block.from_bytes(payload)

        self.assertEqual(received_block.to_bytes(), payload)
        self.assertEqual(received_block.transactions, mined_block.transactions)
        results = await gather(
            peer_validator.accept_block(received_block),
            peer_validator.accept_block(Block.from_bytes(payload)),
        )
        self.assertCountEqual(results, [True, False])
        peer_state = await peer_chain.load_state()
        self.assertEqual(peer_state.tip.block_hash, mined_block.block_hash)
        self.assertEqual(peer_state.utxos.outputs, (await self.chain.load_state()).utxos.outputs)
        self.assertEqual(peer_pool.snapshot().transactions, ())

    async def test_peer_rejects_bad_proof_without_updating_state(self):
        genesis = GenesisBlock(8)
        chain = await self.make_chain(MemoryDatabase(), genesis)
        chain.mempool = self.pool
        validator = chain
        block = child_block(genesis, self.address, self.tx)
        while block.has_valid_proof():
            block.header.nonce += 1

        with self.assertRaisesRegex(ValueError, "Proof of Work"):
            await validator.accept_block(Block.from_bytes(block.to_bytes()))
        state = await chain.load_state()
        self.assertEqual(state.tip.block_hash, genesis.block_hash)
        self.assertEqual(state.utxos.outputs, self.initial.outputs)
        self.assertEqual(self.pool.snapshot().transactions, ())

    async def test_block_decoder_rejects_invalid_fields(self):
        await self.validator.accept_transaction(self.tx)
        block = await self.validator.mine_next_block(Miner(), self.address)
        data = json.loads(block.to_bytes())

        for field, value in (("nonce", True), ("difficulty_bits", "0"), ("tx_root", "0" * 64)):
            with self.subTest(field=field):
                header = {**data["header"], field: value}
                with self.assertRaises(ValueError):
                    Block.from_bytes(json.dumps({**data, "header": header}).encode())

        data["transactions"][1]["inputs"][0]["signature"] = "not-hex"
        with self.assertRaisesRegex(ValueError, "hex"):
            Block.from_bytes(json.dumps(data).encode())
