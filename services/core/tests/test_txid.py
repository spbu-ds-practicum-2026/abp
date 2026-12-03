import hashlib
import json
import unittest

from core.block import Block, BlockHeader, calculate_merkle_root
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet


class StringTxidTests(unittest.TestCase):
    def setUp(self):
        self.key = b"owner"
        self.address = hashlib.sha256(self.key).hexdigest()
        self.previous = "01" * 32
        self.tx = Transaction(
            (TxInput(self.previous, 0, self.key, b"signature"),),
            (TxOutput(self.address, 10),),
        )

    def test_serialization_and_signing_preserve_original_hex_representation(self):
        unsigned = {
            "inputs": [{"previous_tx_id": self.previous, "output_index": 0,
                        "public_key": self.key.hex()}],
            "outputs": [{"recipient": self.address, "amount": 10}],
        }
        # Ранее previous_tx_id был bytes и сериализовался через .hex().
        # При переходе на str сами подписываемые байты не должны измениться.
        expected = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(self.tx.signing_bytes(), expected)
        unsigned["inputs"][0]["signature"] = b"signature".hex()
        full = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(self.tx.to_bytes(), full)
        self.assertEqual(self.tx.tx_id, hashlib.sha256(full).hexdigest())
        self.assertIsInstance(self.tx.tx_id, str)
        self.assertEqual(len(self.tx.tx_id), 64)

    def test_utxo_can_spend_output_of_previous_transaction_with_string_id(self):
        state = UTXOSet()
        state.add(self.previous, 0, TxOutput(self.address, 10))
        verify = lambda key, message, signature: key == self.key and signature == b"signature"
        state.apply(self.tx, verify)
        self.assertNotIn((self.previous, 0), state.outputs)
        self.assertEqual(state.get(self.tx.tx_id, 0).amount, 10)
        next_tx = Transaction(
            (TxInput(self.tx.tx_id, 0, self.key, b"signature"),),
            (TxOutput(self.address, 7), TxOutput(self.address, 3)),
        )
        state.apply(next_tx, verify)
        self.assertNotIn((self.tx.tx_id, 0), state.outputs)
        self.assertTrue(all(isinstance(tx_id, str) for tx_id, _ in state.outputs))
        self.assertEqual(state.spend(next_tx.tx_id, 1).amount, 3)
        with self.assertRaises(ValueError):
            state.apply(next_tx, verify)

    def test_merkle_hashes_raw_digests_not_hex_text(self):
        txs = tuple(Transaction((), (TxOutput(self.address, 50),), height)
                    for height in (1, 2, 3))
        leaves = [hashlib.sha256(tx.to_bytes()).digest() for tx in txs]
        self.assertEqual(calculate_merkle_root(()), hashlib.sha256(b"").hexdigest())
        self.assertEqual(calculate_merkle_root(txs[:1]), txs[0].tx_id)
        left = hashlib.sha256(leaves[0] + leaves[1]).digest()
        right = hashlib.sha256(leaves[2] + leaves[2]).digest()
        self.assertEqual(calculate_merkle_root(txs[:2]), left.hex())
        expected = hashlib.sha256(left + right).hexdigest()
        self.assertEqual(calculate_merkle_root(txs), expected)
        block = Block(BlockHeader(1, "0" * 64, expected, 0, 0, 0), txs)
        self.assertEqual(json.loads(block.to_bytes())["header"]["tx_root"], expected)
