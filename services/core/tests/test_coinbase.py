import hashlib
import json
import unittest
from dataclasses import replace

from chain_fixtures import MemoryDatabase, MemoryMempool, NodeHarness
from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
from core.blockchain import BLOCK_REWARD
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet


class CoinbaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = b"miner"
        self.address = hashlib.sha256(self.key).hexdigest()
        # Подписи здесь тестовые; настоящая криптография передаётся через callback.
        self.chain = NodeHarness(lambda k, m, s: k == self.key and s == b"ok", MemoryDatabase())
        await self.chain.initialize(GenesisBlock(0))
        self.pool = MemoryMempool()
        self.chain.mempool = self.pool
        self.validator = self.chain

    def coinbase(self, height=1):
        return Transaction((), (TxOutput(self.address, BLOCK_REWARD),), height)

    async def block(self, transactions):
        tip = (await self.chain.load_state()).tip
        return Block(
            BlockHeader(
                height=tip.header.height + 1,
                prev_hash=tip.block_hash.hex(),
                tx_root=calculate_merkle_root(transactions),
                timestamp=tip.header.timestamp,
                difficulty_bits=0,
                nonce=0,
            ),
            transactions,
        )

    async def test_empty_mempool_still_produces_reward_and_unique_ids(self):
        first = await self.validator.mine_next_block(Miner(), self.address)
        second = await self.validator.mine_next_block(Miner(), self.address)
        self.assertEqual(first.transactions, (self.coinbase(1),))
        self.assertEqual(second.transactions, (self.coinbase(2),))
        self.assertNotEqual(first.transactions[0].tx_id, second.transactions[0].tx_id)
        self.assertEqual(
            sum(out.amount for out in (await self.chain.load_state()).utxos.outputs.values()), 100
        )
        self.assertEqual(len(self.pool.snapshot().transactions), 0)
        payload = json.loads(second.to_bytes())
        self.assertEqual(payload["transactions"][0]["coinbase_height"], 2)
        self.assertEqual(second.header.tx_root, calculate_merkle_root(second.transactions))

    async def test_reward_can_be_spent_in_next_block(self):
        first = await self.validator.mine_next_block(Miner(), self.address)
        reward = first.transactions[0]
        spend = Transaction(
            (TxInput(reward.tx_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, BLOCK_REWARD),),
        )
        self.assertTrue(await self.validator.accept_transaction(spend))
        second = await self.validator.mine_next_block(Miner(), self.address)
        self.assertEqual(second.transactions[1:], (spend,))
        self.assertNotIn((reward.tx_id, 0), (await self.chain.load_state()).utxos.outputs)
        self.assertEqual(
            (await self.chain.load_state()).utxos.get(spend.tx_id, 0).amount, BLOCK_REWARD
        )
        self.assertEqual(
            sum(out.amount for out in (await self.chain.load_state()).utxos.outputs.values()), 100
        )

    async def test_reward_cannot_be_spent_in_its_own_block(self):
        reward = self.coinbase()
        spend = Transaction(
            (TxInput(reward.tx_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, BLOCK_REWARD),),
        )
        with self.assertRaises(ValueError):
            await self.validator.accept_block(await self.block((reward, spend)))
        self.assertEqual((await self.chain.load_state()).tip.header.height, 0)
        self.assertEqual((await self.chain.load_state()).utxos.outputs, {})

    async def test_invalid_coinbase_rejects_entire_block(self):
        reward = self.coinbase()
        fake_input = TxInput("0" * 64, 0, self.key, b"ok")
        regular = Transaction((fake_input,), reward.outputs)
        cases = {
            "missing": (),
            "ordinary_first": (regular, reward),
            "twice": (reward, reward),
            "with_inputs": (replace(reward, inputs=(fake_input,)),),
            "no_outputs": (replace(reward, outputs=()),),
            "two_outputs": (replace(reward, outputs=reward.outputs * 2),),
            "unmarked_empty_inputs": (replace(reward, coinbase_height=None),),
        }
        for height in (0, 2, -1, True, 1.0, "1"):
            cases[f"height {height!r}"] = (replace(reward, coinbase_height=height),)
        for amount in (0, -1, 49, 51, True, 50.0):
            cases[f"amount {amount!r}"] = (
                replace(reward, outputs=(TxOutput(self.address, amount),)),
            )
        for address in ("", "x" * 64, "0" * 63, "A" * 64, None):
            cases[f"address {address!r}"] = (
                replace(reward, outputs=(TxOutput(address, BLOCK_REWARD),)),
            )
        for name, transactions in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    await self.validator.accept_block(await self.block(transactions))
                self.assertEqual((await self.chain.load_state()).tip.header.height, 0)
                self.assertEqual((await self.chain.load_state()).utxos.outputs, {})

    async def test_coinbase_cannot_enter_mempool_or_normal_apply(self):
        reward = self.coinbase()
        with self.assertRaises(ValueError):
            await self.validator.accept_transaction(reward)
        with self.assertRaises(ValueError):
            UTXOSet().apply(reward, self.chain.verify_signature)
        with self.assertRaises(ValueError):
            reward.signing_bytes()
        self.assertEqual(len(self.pool.snapshot().transactions), 0)
        self.assertEqual((await self.chain.load_state()).utxos.outputs, {})

    async def test_invalid_miner_address_rejected_before_mining(self):
        with self.assertRaises(ValueError):
            await self.validator.mine_next_block(Miner(), "invalid")
        self.assertEqual((await self.chain.load_state()).tip.header.height, 0)

    def test_regular_transaction_serialization_is_unchanged(self):
        tx = Transaction((TxInput("0" * 64, 0, self.key, b"ok"),), (TxOutput(self.address, 10),))
        unsigned = {
            "inputs": [
                {"previous_tx_id": "0" * 64, "output_index": 0, "public_key": self.key.hex()}
            ],
            "outputs": [{"recipient": self.address, "amount": 10}],
        }
        expected_signing = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(tx.signing_bytes(), expected_signing)
        unsigned["inputs"][0]["signature"] = b"ok".hex()
        expected_full = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(tx.to_bytes(), expected_full)
        self.assertEqual(tx.tx_id, hashlib.sha256(expected_full).hexdigest())
