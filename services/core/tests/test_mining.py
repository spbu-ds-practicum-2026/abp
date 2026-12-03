import hashlib
import unittest

from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
from core.blockchain import Blockchain
from node.storage.mempool import Mempool
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from core.validator import Validator


class MiningTests(unittest.TestCase):
    def test_mine_requires_valid_nonce(self):
        block = Block(BlockHeader(1, "0" * 64, calculate_merkle_root(()), 1, 8, 0), ())
        while block.has_valid_proof():
            block.header.nonce += 1
        start = block.header.nonce
        self.assertTrue(Miner().mine(block))
        self.assertGreater(block.header.nonce, start)
        self.assertEqual(block.block_hash[0], 0)

    def test_invalid_difficulty(self):
        block = GenesisBlock(difficulty_bits=-1)
        with self.assertRaises(ValueError):
            Miner().mine(block)

    def test_transfer_from_mempool_to_block(self):
        key = b"alice"
        alice = hashlib.sha256(key).hexdigest()
        bob = hashlib.sha256(b"bob").hexdigest()
        initial_id = bytes(32)
        initial = UTXOSet()
        initial.add(initial_id, 0, TxOutput(alice, 10))
        good_input = TxInput(initial_id, 0, key, b"ok")
        outputs = (TxOutput(bob, 7), TxOutput(alice, 3))
        valid = Transaction((good_input,), outputs)
        bad = Transaction((TxInput(initial_id, 0, key, b"bad"),), outputs)
        conflict = Transaction((good_input,), (TxOutput(alice, 10),))

        # Подпись проверяет тестовая функция. Поиск хеша выполняет майнер.
        chain = Blockchain(lambda k, m, s: k == key and s == b"ok", GenesisBlock(8), initial)
        pool = Mempool()
        validator = Validator(chain, pool)
        with self.assertRaises(ValueError):
            validator.accept_transaction(bad)
        self.assertEqual(len(pool), 0)
        self.assertTrue(validator.accept_transaction(valid))
        self.assertFalse(validator.accept_transaction(valid))
        with self.assertRaises(ValueError):
            validator.accept_transaction(conflict)
        self.assertEqual(pool.get_transactions(), (valid,))
        self.assertEqual(validator.get_valid_transactions(), (valid,))
        self.assertEqual(chain.utxo_set.outputs, initial.outputs)

        block = Miner().mine_next_block(validator, alice)
        self.assertIs(chain.tip, block)
        self.assertEqual(block.header.prev_hash, chain.get_block(0).block_hash.hex())
        self.assertEqual(block.header.height, 1)
        self.assertEqual(block.block_hash[0], 0)
        self.assertEqual(block.transactions[1:], (valid,))
        expected_utxos = {(valid.tx_id, i): out for i, out in enumerate(outputs)}
        expected_utxos[(block.transactions[0].tx_id, 0)] = TxOutput(alice, chain.block_reward)
        self.assertEqual(chain.utxo_set.outputs, expected_utxos)
        self.assertEqual(pool.get_transactions(), ())

    def test_spend_mined_output_in_next_block(self):
        alice_key, bob_key = b"alice", b"bob"
        alice, bob, carol = [hashlib.sha256(key).hexdigest() for key in (alice_key, bob_key, b"carol")]
        initial_id = bytes(32)
        initial = UTXOSet()
        initial.add(initial_id, 0, TxOutput(alice, 10))

        payment = Transaction(
            (TxInput(initial_id, 0, alice_key, b"alice-signature"),),
            (TxOutput(bob, 7), TxOutput(alice, 3)),
        )
        onward = Transaction(
            (TxInput(payment.tx_id, 0, bob_key, b"bob-signature"),),
            (TxOutput(carol, 5), TxOutput(bob, 2)),
        )
        # Тестовый проверяющий принимает только эти два подписанных сообщения.
        signatures = {
            (alice_key, payment.signing_bytes(), b"alice-signature"),
            (bob_key, onward.signing_bytes(), b"bob-signature"),
        }
        genesis = GenesisBlock(difficulty_bits=8)
        chain = Blockchain(lambda k, m, s: (k, m, s) in signatures, genesis, initial)
        pool = Mempool()
        validator = Validator(chain, pool)
        miner = Miner()

        # В первом блоке Алиса платит Бобу и получает сдачу.
        validator.accept_transaction(payment)
        first = miner.mine_next_block(validator, alice)
        self.assertEqual(first.transactions[1:], (payment,))
        self.assertEqual(first.header.prev_hash, genesis.block_hash.hex())
        self.assertEqual(first.block_hash[0], 0)
        self.assertEqual(chain.utxo_set.outputs, {
            (first.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
            (payment.tx_id, 0): TxOutput(bob, 7),
            (payment.tx_id, 1): TxOutput(alice, 3),
        })
        self.assertEqual(len(pool), 0)

        # Во втором блоке Боб тратит полученный выход. Повтор платежа Алисы уже недействителен.
        with self.assertRaises(ValueError):
            validator.accept_transaction(payment)
        validator.accept_transaction(onward)
        second = miner.mine_next_block(validator, alice)
        self.assertEqual(second.transactions[1:], (onward,))
        self.assertEqual(second.header.prev_hash, first.block_hash.hex())
        self.assertEqual(second.block_hash[0], 0)
        self.assertEqual(chain.blocks, [genesis, first, second])
        self.assertEqual(chain.tip.header.height, 2)
        self.assertEqual(chain.utxo_set.outputs, {
            (payment.tx_id, 1): TxOutput(alice, 3),
            (first.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
            (second.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
            (onward.tx_id, 0): TxOutput(carol, 5),
            (onward.tx_id, 1): TxOutput(bob, 2),
        })
        self.assertEqual(pool.get_transactions(), ())

    def test_revalidate_after_external_block(self):
        # Подтверждение родителя сохраняет потомка; конфликт удаляет обоих.
        for conflicting in (False, True):
            with self.subTest(conflicting=conflicting):
                key = b"alice"
                address = hashlib.sha256(key).hexdigest()
                initial = UTXOSet()
                initial.add(bytes(32), 0, TxOutput(address, 10))
                chain = Blockchain(
                    lambda k, m, s: k == key and s == b"ok",
                    GenesisBlock(0),
                    initial,
                )
                pool = Mempool()
                validator = Validator(chain, pool)
                parent = Transaction(
                    (TxInput(bytes(32), 0, key, b"ok"),),
                    (TxOutput(address, 7), TxOutput(address, 3)),
                )
                child = Transaction(
                    (TxInput(parent.tx_id, 0, key, b"ok"),),
                    (TxOutput(address, 7),),
                )
                validator.accept_transaction(parent)
                validator.accept_transaction(child)
                self.assertEqual(validator.get_valid_transactions(), (parent, child))
                self.assertEqual(chain.utxo_set.outputs, initial.outputs)

                included = Transaction(parent.inputs, (TxOutput(address, 10),)) if conflicting else parent
                coinbase = Transaction(
                    (), (TxOutput(address, chain.block_reward),), coinbase_height=1
                )
                block = Block(
                    BlockHeader(
                        height=1,
                        prev_hash=chain.tip.block_hash.hex(),
                        tx_root=calculate_merkle_root((coinbase, included)),
                        timestamp=chain.tip.header.timestamp,
                        difficulty_bits=0,
                        nonce=0,
                    ),
                    (coinbase, included),
                )
                chain.add_block(block)
                for transaction in block.transactions:
                    pool.remove(transaction.tx_id)
                confirmed_utxos = chain.utxo_set.outputs.copy()
                staged = validator.revalidate_mempool()

                self.assertEqual(pool.get_transactions(), () if conflicting else (child,))
                self.assertEqual(chain.utxo_set.outputs, confirmed_utxos)
                if not conflicting:
                    self.assertNotIn((parent.tx_id, 0), staged.outputs)
                    self.assertEqual(staged.get(child.tx_id, 0), TxOutput(address, 7))
