import hashlib
import unittest
from dataclasses import replace

from chain_fixtures import child_block
from core.block import Block, GenesisBlock
from core.blockchain import Blockchain, ChainState
from core.miner import Miner
from core.signatures import verify_ed25519
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from core.validator import MempoolSnapshot, Validator
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class ConsensusTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw()
        self.address = hashlib.sha256(self.public).hexdigest()
        self.initial = UTXOSet()
        self.initial.add("01" * 32, 0, TxOutput(self.address, 10))
        self.chain = Blockchain(verify_ed25519)
        self.genesis = GenesisBlock(0, timestamp=1, initial_utxos=self.initial)
        self.state = ChainState(self.genesis, self.initial)

    def transfer(self, index, recipient):
        entry = TxInput("01" * 32, index, self.public, b"")
        tx = Transaction((entry,), (TxOutput(self.address, 3), TxOutput(recipient, 7)))
        signed = replace(entry, signature=self.key.sign(tx.signing_bytes()))
        return replace(tx, inputs=(signed,))

    def test_invalid_second_recipient_rejected_in_pool_and_block(self):
        validator = Validator(self.chain)
        before = self.initial.outputs.copy()
        for address in ("", "bad-address", "a" * 63, "a" * 65, "A" * 64, "z" * 64):
            with self.subTest(address=address):
                tx = self.transfer(0, address)
                with self.assertRaisesRegex(ValueError, "Адрес получателя"):
                    validator.accept_transaction(tx, self.initial, MempoolSnapshot())
                block = child_block(self.genesis, self.address, tx)
                with self.assertRaisesRegex(ValueError, "Адрес получателя"):
                    validator.prepare_block(block, self.state)
                self.assertEqual(self.initial.outputs, before)

    def test_empty_genesis_has_one_encoding(self):
        default = GenesisBlock()
        explicit = GenesisBlock(initial_utxos=UTXOSet())
        self.assertEqual(default.to_bytes(), explicit.to_bytes())
        decoded = Block.from_bytes(default.to_bytes())
        self.assertEqual(decoded.block_hash, default.block_hash)
        self.assertEqual(decoded.initial_utxos.outputs, {})
        self.assertNotEqual(self.genesis.block_hash, GenesisBlock(0, timestamp=1).block_hash)

    def test_miner_caps_at_100_and_validator_rejects_101(self):
        for index in range(1, 101):
            self.initial.add("01" * 32, index, TxOutput(self.address, 10))
        genesis = GenesisBlock(0, initial_utxos=self.initial)
        state = ChainState(genesis, self.initial)
        transfers = tuple(self.transfer(i, self.address) for i in range(101))
        candidate = Miner().build_next_block(genesis, transfers, self.address)
        self.assertEqual(candidate.transactions[1:], transfers[:100])
        self.assertIsNotNone(self.chain.prepare_block(candidate, state))
        oversized = child_block(genesis, self.address, *transfers)
        with self.assertRaisesRegex(ValueError, "лимит"):
            self.chain.prepare_block(oversized, state)

    def test_duplicate_txid_with_valid_merkle_root_and_proof(self):
        tx = self.transfer(0, self.address)
        block = child_block(self.genesis, self.address, tx, tx)
        self.assertTrue(block.has_valid_proof())
        with self.assertRaisesRegex(ValueError, "повторяющийся txId"):
            self.chain.prepare_block(block, self.state)

    def test_header_must_match_parent_rules(self):
        block = child_block(self.genesis, self.address)
        for field, value, reason in (
            ("difficulty_bits", 1, "Сложность"),
            ("timestamp", 0, "Время"),
        ):
            with self.subTest(field=field):
                changed = Block(replace(block.header, **{field: value}), block.transactions)
                with self.assertRaisesRegex(ValueError, reason):
                    self.chain.prepare_block(changed, self.state)
