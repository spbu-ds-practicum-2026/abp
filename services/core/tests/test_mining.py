import hashlib
import unittest
from threading import Event

from chain_fixtures import MemoryDatabase, MemoryMempool, NodeHarness
from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
from core.miner import Miner
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet


class MiningTests(unittest.IsolatedAsyncioTestCase):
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

    def test_mining_can_be_interrupted(self):
        block = Block(BlockHeader(1, "0" * 64, calculate_merkle_root(()), 1, 256, 0), ())
        stop = Event()
        stop.set()
        self.assertFalse(Miner().mine(block, stop))

    async def test_transfer_from_mempool_to_block(self):
        key = b"alice"
        alice = hashlib.sha256(key).hexdigest()
        bob = hashlib.sha256(b"bob").hexdigest()
        initial_id = "0" * 64
        initial = UTXOSet()
        initial.add(initial_id, 0, TxOutput(alice, 10))
        good_input = TxInput(initial_id, 0, key, b"ok")
        outputs = (TxOutput(bob, 7), TxOutput(alice, 3))
        valid = Transaction((good_input,), outputs)
        bad = Transaction((TxInput(initial_id, 0, key, b"bad"),), outputs)
        conflict = Transaction((good_input,), (TxOutput(alice, 10),))

        # Подпись проверяет тестовая функция. Поиск хеша выполняет майнер.
        chain = NodeHarness(lambda k, m, s: k == key and s == b"ok", MemoryDatabase())
        await chain.initialize(GenesisBlock(8), initial)
        pool = MemoryMempool()
        chain.mempool = pool
        validator = chain
        with self.assertRaises(ValueError):
            await validator.accept_transaction(bad)
        self.assertEqual(len(pool.snapshot().transactions), 0)
        self.assertTrue(await validator.accept_transaction(valid))
        self.assertFalse(await validator.accept_transaction(valid))
        with self.assertRaises(ValueError):
            await validator.accept_transaction(conflict)
        self.assertEqual(pool.snapshot().transactions, (valid,))
        self.assertEqual(await validator.get_valid_transactions(), (valid,))
        self.assertEqual((await chain.load_state()).utxos.outputs, initial.outputs)

        block = await validator.mine_next_block(Miner(), alice)
        self.assertEqual((await chain.load_state()).tip.block_hash, block.block_hash)
        self.assertEqual(block.header.prev_hash, (await chain.get_block(0)).block_hash.hex())
        self.assertEqual(block.header.height, 1)
        self.assertEqual(block.block_hash[0], 0)
        self.assertEqual(block.transactions[1:], (valid,))
        expected_utxos = {(valid.tx_id, i): out for i, out in enumerate(outputs)}
        expected_utxos[(block.transactions[0].tx_id, 0)] = TxOutput(alice, chain.block_reward)
        self.assertEqual((await chain.load_state()).utxos.outputs, expected_utxos)
        self.assertEqual(pool.snapshot().transactions, ())

    async def test_spend_mined_output_in_next_block(self):
        alice_key, bob_key = b"alice", b"bob"
        alice, bob, carol = [
            hashlib.sha256(key).hexdigest() for key in (alice_key, bob_key, b"carol")
        ]
        initial_id = "0" * 64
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
        chain = NodeHarness(lambda k, m, s: (k, m, s) in signatures, MemoryDatabase())
        await chain.initialize(genesis, initial)
        pool = MemoryMempool()
        chain.mempool = pool
        validator = chain
        miner = Miner()

        # В первом блоке Алиса платит Бобу и получает сдачу.
        await validator.accept_transaction(payment)
        first = await validator.mine_next_block(miner, alice)
        self.assertEqual(first.transactions[1:], (payment,))
        self.assertEqual(first.header.prev_hash, genesis.block_hash.hex())
        self.assertEqual(first.block_hash[0], 0)
        self.assertEqual(
            (await chain.load_state()).utxos.outputs,
            {
                (first.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
                (payment.tx_id, 0): TxOutput(bob, 7),
                (payment.tx_id, 1): TxOutput(alice, 3),
            },
        )
        self.assertEqual(len(pool.snapshot().transactions), 0)

        # Во втором блоке Боб тратит полученный выход. Повтор платежа Алисы уже недействителен.
        with self.assertRaises(ValueError):
            await validator.accept_transaction(payment)
        await validator.accept_transaction(onward)
        second = await validator.mine_next_block(miner, alice)
        self.assertEqual(second.transactions[1:], (onward,))
        self.assertEqual(second.header.prev_hash, first.block_hash.hex())
        self.assertEqual(second.block_hash[0], 0)
        self.assertEqual(
            [(await chain.get_block(height)).block_hash for height in range(3)],
            [genesis.block_hash, first.block_hash, second.block_hash],
        )
        self.assertEqual((await chain.load_state()).tip.header.height, 2)
        self.assertEqual(
            (await chain.load_state()).utxos.outputs,
            {
                (payment.tx_id, 1): TxOutput(alice, 3),
                (first.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
                (second.transactions[0].tx_id, 0): TxOutput(alice, chain.block_reward),
                (onward.tx_id, 0): TxOutput(carol, 5),
                (onward.tx_id, 1): TxOutput(bob, 2),
            },
        )
        self.assertEqual(pool.snapshot().transactions, ())

    async def test_revalidate_after_external_block(self):
        # Подтверждение родителя сохраняет потомка; конфликт удаляет обоих.
        for conflicting in (False, True):
            with self.subTest(conflicting=conflicting):
                key = b"alice"
                address = hashlib.sha256(key).hexdigest()
                initial = UTXOSet()
                initial.add("0" * 64, 0, TxOutput(address, 10))
                chain = NodeHarness(
                    lambda k, m, s, key=key: k == key and s == b"ok",
                    MemoryDatabase(),
                )
                await chain.initialize(GenesisBlock(0), initial)
                pool = MemoryMempool()
                chain.mempool = pool
                validator = chain
                parent = Transaction(
                    (TxInput("0" * 64, 0, key, b"ok"),),
                    (TxOutput(address, 7), TxOutput(address, 3)),
                )
                child = Transaction(
                    (TxInput(parent.tx_id, 0, key, b"ok"),),
                    (TxOutput(address, 7),),
                )
                await validator.accept_transaction(parent)
                await validator.accept_transaction(child)
                self.assertEqual(await validator.get_valid_transactions(), (parent, child))
                self.assertEqual((await chain.load_state()).utxos.outputs, initial.outputs)

                included = (
                    Transaction(parent.inputs, (TxOutput(address, 10),)) if conflicting else parent
                )
                coinbase = Transaction(
                    (), (TxOutput(address, chain.block_reward),), coinbase_height=1
                )
                block = Block(
                    BlockHeader(
                        height=1,
                        prev_hash=(await chain.load_state()).tip.block_hash.hex(),
                        tx_root=calculate_merkle_root((coinbase, included)),
                        timestamp=(await chain.load_state()).tip.header.timestamp,
                        difficulty_bits=0,
                        nonce=0,
                    ),
                    (coinbase, included),
                )
                await validator.accept_block(block)
                confirmed_utxos = (await chain.load_state()).utxos.outputs.copy()
                staged = await validator.revalidate_mempool()

                self.assertEqual(pool.snapshot().transactions, () if conflicting else (child,))
                self.assertEqual((await chain.load_state()).utxos.outputs, confirmed_utxos)
                if not conflicting:
                    self.assertNotIn((parent.tx_id, 0), staged.outputs)
                    self.assertEqual(staged.get(child.tx_id, 0), TxOutput(address, 7))
