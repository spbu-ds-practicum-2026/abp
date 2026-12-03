import hashlib
import json
import unittest
from dataclasses import replace

from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
from core.blockchain import BLOCK_REWARD, Blockchain
from node.storage.mempool import Mempool
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from core.validator import Validator


class CoinbaseTests(unittest.TestCase):
    def setUp(self):
        self.key = b"miner"
        self.address = hashlib.sha256(self.key).hexdigest()
        # Подписи здесь тестовые; настоящая криптография передаётся через callback.
        self.chain = Blockchain(
            lambda k, m, s: k == self.key and s == b"ok", GenesisBlock(0)
        )
        self.pool = Mempool()
        self.validator = Validator(self.chain, self.pool)

    def coinbase(self, height=1):
        return Transaction((), (TxOutput(self.address, BLOCK_REWARD),), height)

    def block(self, transactions):
        return Block(
            BlockHeader(
                height=self.chain.tip.header.height + 1,
                prev_hash=self.chain.tip.block_hash.hex(),
                tx_root=calculate_merkle_root(transactions),
                timestamp=self.chain.tip.header.timestamp,
                difficulty_bits=0,
                nonce=0,
            ),
            transactions,
        )

    def test_empty_mempool_still_produces_reward_and_unique_ids(self):
        first = Miner().mine_next_block(self.validator, self.address)
        second = Miner().mine_next_block(self.validator, self.address)
        self.assertEqual(first.transactions, (self.coinbase(1),))
        self.assertEqual(second.transactions, (self.coinbase(2),))
        self.assertNotEqual(first.transactions[0].tx_id, second.transactions[0].tx_id)
        self.assertEqual(sum(out.amount for out in self.chain.utxo_set.outputs.values()), 100)
        self.assertEqual(len(self.pool), 0)
        payload = json.loads(second.to_bytes())
        self.assertEqual(payload["transactions"][0]["coinbase_height"], 2)
        self.assertEqual(second.header.tx_root, calculate_merkle_root(second.transactions))

    def test_reward_can_be_spent_in_next_block(self):
        first = Miner().mine_next_block(self.validator, self.address)
        reward = first.transactions[0]
        spend = Transaction(
            (TxInput(reward.tx_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, BLOCK_REWARD),),
        )
        self.assertTrue(self.validator.accept_transaction(spend))
        second = Miner().mine_next_block(self.validator, self.address)
        self.assertEqual(second.transactions[1:], (spend,))
        self.assertNotIn((reward.tx_id, 0), self.chain.utxo_set.outputs)
        self.assertEqual(self.chain.utxo_set.get(spend.tx_id, 0).amount, BLOCK_REWARD)
        self.assertEqual(sum(out.amount for out in self.chain.utxo_set.outputs.values()), 100)

    def test_reward_cannot_be_spent_in_its_own_block(self):
        reward = self.coinbase()
        spend = Transaction(
            (TxInput(reward.tx_id, 0, self.key, b"ok"),),
            (TxOutput(self.address, BLOCK_REWARD),),
        )
        with self.assertRaises(ValueError):
            self.chain.add_block(self.block((reward, spend)))
        self.assertEqual(self.chain.tip.header.height, 0)
        self.assertEqual(self.chain.utxo_set.outputs, {})

    def test_invalid_coinbase_rejects_entire_block(self):
        reward = self.coinbase()
        fake_input = TxInput(bytes(32), 0, self.key, b"ok")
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
                    self.chain.add_block(self.block(transactions))
                self.assertEqual(self.chain.tip.header.height, 0)
                self.assertEqual(self.chain.utxo_set.outputs, {})

    def test_coinbase_cannot_enter_mempool_or_normal_apply(self):
        reward = self.coinbase()
        with self.assertRaises(ValueError):
            self.validator.accept_transaction(reward)
        with self.assertRaises(ValueError):
            UTXOSet().apply(reward, self.chain.verify_signature)
        with self.assertRaises(ValueError):
            reward.signing_bytes()
        self.assertEqual(len(self.pool), 0)
        self.assertEqual(self.chain.utxo_set.outputs, {})

    def test_invalid_miner_address_rejected_before_mining(self):
        with self.assertRaises(ValueError):
            Miner().mine_next_block(self.validator, "invalid")
        self.assertEqual(self.chain.tip.header.height, 0)

    def test_regular_transaction_serialization_is_unchanged(self):
        tx = Transaction((TxInput(bytes(32), 0, self.key, b"ok"),),
                         (TxOutput(self.address, 10),))
        unsigned = {
            "inputs": [{"previous_tx_id": bytes(32).hex(), "output_index": 0,
                        "public_key": self.key.hex()}],
            "outputs": [{"recipient": self.address, "amount": 10}],
        }
        expected_signing = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(tx.signing_bytes(), expected_signing)
        unsigned["inputs"][0]["signature"] = b"ok".hex()
        expected_full = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(tx.to_bytes(), expected_full)
        self.assertEqual(tx.tx_id, hashlib.sha256(expected_full).digest())
