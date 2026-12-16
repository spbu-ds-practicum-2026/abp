import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import grpc
from adaptix.load_error import LoadError
from core.block import Block, BlockHeader, GenesisBlock, calculate_merkle_root
from core.blockchain import Blockchain, ChainState
from core.signatures import verify_ed25519
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dature.errors import DatureConfigError
from node.config import load_config
from node.storage.blocks import AllocationConfig, BlockStorage, Placement, Segment
from shard.generated.pmwallet.storage.v1.shard_pb2 import PutBlockRequest
from shard.generated.pmwallet.storage.v1.shard_pb2_grpc import ShardServiceStub
from shard.service import ShardService, shard_server
from sqlalchemy.exc import IntegrityError


def next_block(
    parent: Block,
    nonce: int = 0,
    *,
    miner: str = "ab" * 32,
    transfers: tuple[Transaction, ...] = (),
) -> Block:
    height = parent.header.height + 1
    transactions = (Transaction((), (TxOutput(miner, 50),), coinbase_height=height), *transfers)
    header = BlockHeader(
        height=height,
        prev_hash=parent.block_hash.hex(),
        tx_root=calculate_merkle_root(transactions),
        timestamp=height,
        difficulty_bits=0,
        nonce=nonce,
    )
    return Block(header, transactions)


class ShardedStorageTests(unittest.IsolatedAsyncioTestCase):
    def test_node_toml_loads_allocation_and_accepts_environment_overrides(self) -> None:
        path = self.path / "config.toml"
        path.write_text(
            'database_path = "default.db"\n'
            '[allocation]\nrange_size = 4\nsegment_size = 2\nshard_endpoints = ["shard:5101"]\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"DATABASE_PATH": "override.db"}, clear=True):
            config = load_config(path)
        self.assertEqual(config.database_path, "override.db")
        self.assertEqual(config.allocation, AllocationConfig(4, 2, ("shard:5101",)))

        path.write_text(
            '[allocation]\nrange_size = 5\nsegment_size = 2\nshard_endpoints = ["shard:5101"]\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(DatureConfigError):
            load_config(path)

    def test_allocation_json_rejects_invalid_types_and_policy(self) -> None:
        path = self.path / "allocation.json"
        valid = {"range_size": 4, "segment_size": 2, "shard_endpoints": ["a"]}
        for override in (
            {"range_size": "4"},
            {"segment_size": 3},
            {"shard_endpoints": ["a", "a"]},
            {"shard_endpoints": [" "]},
        ):
            path.write_text(json.dumps(valid | override))
            with self.subTest(override=override), self.assertRaises(DatureConfigError):
                AllocationConfig.from_file(path)

    def test_placement_loads_legacy_json_array(self) -> None:
        path = self.path / "placement.json"
        segment = {
            "height_from": 0,
            "height_to": 2,
            "range_from": 0,
            "range_to": 4,
            "grpc_endpoint": "shard:5101",
        }
        path.write_text(json.dumps([segment]))
        self.assertEqual(Placement.from_file(path).endpoint_at(0), "shard:5101")
        for override in ({"height_from": "0"}, {"unknown": 0}):
            path.write_text(json.dumps([segment | override]))
            with self.subTest(override=override), self.assertRaises(LoadError):
                Placement.from_file(path)

    async def test_genesis_allocations_are_committed_and_decoded(self) -> None:
        initial = UTXOSet()
        initial.add("12" * 32, 0, TxOutput("ab" * 32, 100))
        genesis = GenesisBlock(difficulty_bits=0, initial_utxos=initial)
        decoded = Block.from_bytes(genesis.to_bytes())
        self.assertEqual(decoded.block_hash, genesis.block_hash)
        self.assertEqual(decoded.initial_utxos.outputs, initial.outputs)

        altered = json.loads(genesis.to_bytes())
        altered["genesis_outputs"][0][3] = 101
        with self.assertRaises(ValueError):
            Block.from_bytes(json.dumps(altered).encode())

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.node_db = self.path / "node.db"
        self.placement = Placement(
            [
                Segment(0, 2, 0, 4, self.endpoint("a")),
                Segment(2, 4, 0, 4, self.endpoint("b")),
                Segment(4, 6, 4, 8, self.endpoint("a")),
            ]
        )
        self.chain = [GenesisBlock(difficulty_bits=0)]
        for _ in range(4):
            self.chain.append(next_block(self.chain[-1]))

    def endpoint(self, name: str) -> str:
        return f"unix:{self.path / f'{name}.sock'}"

    @asynccontextmanager
    async def shard(self, name: str):
        async with shard_server(self.path / f"{name}.db", self.endpoint(name)):
            yield

    def stored_blocks(self, name: str) -> list[tuple[int, bytes]]:
        with closing(sqlite3.connect(self.path / f"{name}.db")) as db:
            return db.execute(
                "SELECT height, block_hash FROM blocks ORDER BY height, block_hash"
            ).fetchall()

    def assigned_segments(self) -> list[tuple[int, int, str]]:
        with closing(sqlite3.connect(self.node_db)) as db:
            return db.execute(
                "SELECT height_from, height_to, grpc_endpoint "
                "FROM segment_placement ORDER BY height_from"
            ).fetchall()

    async def test_auto_allocation_retries_same_shard_after_restart(self) -> None:
        allocation = AllocationConfig(4, 2, (self.endpoint("a"), self.endpoint("b")))
        block = self.chain[2]
        async with (
            self.shard("a"),
            BlockStorage(self.node_db).open(allocation=allocation) as store,
        ):
            for parent in self.chain[:2]:
                await store.save_validated_block(parent)
            self.assertEqual(self.assigned_segments(), [(0, 2, self.endpoint("a"))])
            with self.assertRaises(grpc.aio.AioRpcError) as error:
                await store.save_validated_block(block)
            self.assertEqual(error.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertIsNone(await store.read_block(block.block_hash))
            self.assertEqual(
                self.assigned_segments(),
                [(0, 2, self.endpoint("a")), (2, 4, self.endpoint("b"))],
            )

        async with self.shard("a"), self.shard("b"), BlockStorage(self.node_db).open() as store:
            for item in self.chain[2:]:
                await store.save_validated_block(item)
            await store.save_validated_block(block)
            self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())
        self.assertEqual(
            self.assigned_segments(),
            [
                (0, 2, self.endpoint("a")),
                (2, 4, self.endpoint("b")),
                (4, 6, self.endpoint("a")),
            ],
        )
        self.assertEqual(
            self.stored_blocks("b"), [(2, block.block_hash), (3, self.chain[3].block_hash)]
        )
        self.assertEqual(
            self.stored_blocks("a"), [(h, self.chain[h].block_hash) for h in (0, 1, 4)]
        )

    async def test_grpc_retries_after_lost_write_reply(self) -> None:
        put_block = ShardService.PutBlock
        attempts = 0

        async def lose_first_reply(service, message, context):
            nonlocal attempts
            attempts += 1
            response = await put_block(service, message, context)
            if attempts == 1:
                await context.abort(grpc.StatusCode.UNAVAILABLE, "lost reply")
            return response

        block = self.chain[0]
        with patch.object(ShardService, "PutBlock", lose_first_reply):
            async with self.shard("a"), BlockStorage(self.node_db).open(self.placement) as store:
                await store.save_validated_block(block)
                self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())
        self.assertEqual(attempts, 2)
        self.assertEqual(self.stored_blocks("a"), [(0, block.block_hash)])

    async def test_reorganization_is_atomic_across_shards(self) -> None:
        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes_raw()
        initial = UTXOSet()
        initial_id = "12" * 32
        initial.add(initial_id, 0, TxOutput(hashlib.sha256(public_key).hexdigest(), 100))

        def signed_transfer(recipient: str) -> Transaction:
            tx_input = TxInput(initial_id, 0, public_key, b"")
            unsigned = Transaction((tx_input,), (TxOutput(recipient, 100),))
            return replace(
                unsigned,
                inputs=(replace(tx_input, signature=private_key.sign(unsigned.signing_bytes())),),
            )

        base = GenesisBlock(difficulty_bits=0, initial_utxos=initial)
        old_transfer, new_transfer = signed_transfer("01" * 32), signed_transfer("02" * 32)
        old_first = next_block(base, transfers=(old_transfer,))
        old_tip = next_block(old_first)
        new_first = next_block(base, miner="cd" * 32, transfers=(new_transfer,))
        new_second = next_block(new_first, miner="cd" * 32)
        new_tip = next_block(new_second, miner="cd" * 32)

        async with (
            self.shard("a"),
            self.shard("b"),
            BlockStorage(self.node_db).open(self.placement) as store,
        ):
            for block in (base, old_first, old_tip, new_first, new_second, new_tip):
                await store.save_validated_block(block)
            self.assertTrue(
                await store.canonical.consider_tip(base.block_hash, initial_utxos=initial)
            )
            self.assertTrue(await store.canonical.consider_tip(old_tip.block_hash))
            self.assertFalse(await store.canonical.consider_tip(new_second.block_hash))
            before = await store.canonical.snapshot()
            self.assertEqual(before[0], old_tip.block_hash)

        async with self.shard("a"), BlockStorage(self.node_db).open() as store:
            with self.assertRaises(grpc.aio.AioRpcError):
                await store.canonical.consider_tip(new_tip.block_hash)
            self.assertEqual(await store.canonical.snapshot(), before)

        async with self.shard("a"), self.shard("b"), BlockStorage(self.node_db).open() as store:
            with closing(sqlite3.connect(self.node_db)) as db, db:
                db.execute(
                    "CREATE TRIGGER reject_utxo BEFORE INSERT ON utxos "
                    "BEGIN SELECT RAISE(ABORT, 'simulated state failure'); END"
                )
            with self.assertRaises(IntegrityError):
                await store.canonical.consider_tip(new_tip.block_hash)
            self.assertEqual(await store.canonical.snapshot(), before)
            with closing(sqlite3.connect(self.node_db)) as db, db:
                tx = db.execute(
                    "SELECT block_hash FROM canonical_transactions WHERE tx_id = ?",
                    (bytes.fromhex(old_transfer.tx_id),),
                ).fetchone()
                self.assertEqual(tx, (old_first.block_hash,))
                db.execute("DROP TRIGGER reject_utxo")

            self.assertTrue(await store.canonical.consider_tip(new_tip.block_hash))
            self.assertFalse(await store.canonical.consider_tip(new_tip.block_hash))
            expected_utxos = UTXOSet()
            expected_utxos.outputs = initial.outputs.copy()
            parent = base
            blockchain = Blockchain(verify_ed25519)
            for block in (new_first, new_second, new_tip):
                update = blockchain.prepare_block(block, ChainState(parent, expected_utxos))
                self.assertIsNotNone(update)
                expected_utxos = update.utxos
                parent = block
            self.assertEqual(
                await store.canonical.snapshot(), (new_tip.block_hash, expected_utxos.outputs)
            )
            self.assertEqual(await store.read_block(old_tip.block_hash), old_tip.to_bytes())
            with closing(sqlite3.connect(self.node_db)) as db:
                tx_ids = {
                    row[0].hex() for row in db.execute("SELECT tx_id FROM canonical_transactions")
                }
            self.assertEqual(
                tx_ids,
                {
                    tx.tx_id
                    for block in (new_first, new_second, new_tip)
                    for tx in block.transactions
                },
            )

    async def test_parallel_writes_share_one_new_assignment(self) -> None:
        allocation = AllocationConfig(4, 2, (self.endpoint("a"), self.endpoint("b")))
        fork = next_block(self.chain[1], nonce=1)
        async with (
            self.shard("a"),
            self.shard("b"),
            BlockStorage(self.node_db).open(allocation=allocation) as first,
            BlockStorage(self.node_db).open() as second,
        ):
            for parent in self.chain[:2]:
                await first.save_validated_block(parent)
            await asyncio.gather(
                first.save_validated_block(self.chain[2]), second.save_validated_block(fork)
            )
            for block in self.chain[3:]:
                await first.save_validated_block(block)
        self.assertEqual(
            self.assigned_segments(),
            [(0, 2, self.endpoint("a")), (2, 4, self.endpoint("b")), (4, 6, self.endpoint("a"))],
        )
        self.assertEqual(
            self.stored_blocks("b"),
            sorted((item.header.height, item.block_hash) for item in [*self.chain[2:4], fork]),
        )

    async def test_existing_placement_can_add_shards_at_end_of_cycle(self) -> None:
        initial = Placement(self.placement.segments[:2])
        endpoints = (self.endpoint("a"), self.endpoint("b"))
        async with (
            self.shard("a"),
            self.shard("b"),
            BlockStorage(self.node_db).open(initial) as store,
        ):
            for block in self.chain[:4]:
                await store.save_validated_block(block)

        async with BlockStorage(self.node_db).open(allocation=AllocationConfig(4, 2, endpoints)):
            self.assertEqual(self.assigned_segments(), [(0, 2, endpoints[0]), (2, 4, endpoints[1])])

        expanded = AllocationConfig(4, 2, (*endpoints, self.endpoint("c")))
        async with (
            self.shard("c"),
            BlockStorage(self.node_db).open(allocation=expanded) as store,
        ):
            block = self.chain[4]
            await store.save_validated_block(block)
            self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())
        self.assertEqual(
            self.assigned_segments(),
            [(0, 2, endpoints[0]), (2, 4, endpoints[1]), (4, 6, expanded.shard_endpoints[2])],
        )
        self.assertEqual(self.stored_blocks("c"), [(4, block.block_hash)])

    async def test_boundaries_fork_and_restart(self) -> None:
        fork = next_block(self.chain[3], nonce=1)
        async with self.shard("a"), self.shard("b"):
            async with BlockStorage(self.node_db).open(self.placement) as store:
                for block in [*self.chain, fork, self.chain[-1]]:
                    await store.save_validated_block(block)
            self.assertEqual(
                self.stored_blocks("a"),
                sorted(
                    (block.header.height, block.block_hash)
                    for block in [self.chain[0], self.chain[1], self.chain[4], fork]
                ),
            )
            self.assertEqual(
                self.stored_blocks("b"),
                [(height, self.chain[height].block_hash) for height in (2, 3)],
            )

        async with self.shard("a"), self.shard("b"), BlockStorage(self.node_db).open() as store:
            for block in [*self.chain, fork]:
                self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())

    async def test_shard_outage_does_not_publish_index_entry(self) -> None:
        block = self.chain[2]
        async with self.shard("a"), BlockStorage(self.node_db).open(self.placement) as store:
            for parent in self.chain[:2]:
                await store.save_validated_block(parent)
            with self.assertRaises(grpc.aio.AioRpcError) as error:
                await store.save_validated_block(block)
            self.assertEqual(error.exception.code(), grpc.StatusCode.UNAVAILABLE)
            self.assertIsNone(await store.read_block(block.block_hash))
            self.assertEqual(
                await store.read_block(self.chain[1].block_hash), self.chain[1].to_bytes()
            )

        async with self.shard("b"), BlockStorage(self.node_db).open() as store:
            await store.save_validated_block(block)
            self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())

    async def test_retry_after_body_commit_and_index_failure(self) -> None:
        block = self.chain[0]
        async with self.shard("a"), BlockStorage(self.node_db).open(self.placement) as store:
            with closing(sqlite3.connect(self.node_db)) as db, db:
                db.execute(
                    "CREATE TRIGGER reject_index BEFORE INSERT ON block_index "
                    "BEGIN SELECT RAISE(ABORT, 'simulated index failure'); END"
                )
            with self.assertRaises(IntegrityError):
                await store.save_validated_block(block)
            self.assertEqual(self.stored_blocks("a"), [(0, block.block_hash)])
            self.assertIsNone(await store.read_block(block.block_hash))
            with closing(sqlite3.connect(self.node_db)) as db, db:
                db.execute("DROP TRIGGER reject_index")
            await store.save_validated_block(block)
            self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())
            self.assertEqual(self.stored_blocks("a"), [(0, block.block_hash)])

    async def test_shard_protects_existing_payload(self) -> None:
        block = self.chain[0]
        async with (
            self.shard("a"),
            BlockStorage(self.node_db).open(self.placement) as store,
            grpc.aio.insecure_channel(self.endpoint("a")) as channel,
        ):
            await store.save_validated_block(block)
            with self.assertRaises(grpc.aio.AioRpcError) as error:
                await ShardServiceStub(channel).PutBlock(
                    PutBlockRequest(height=0, block_hash=block.block_hash, payload=b"other")
                )
            self.assertEqual(error.exception.code(), grpc.StatusCode.ALREADY_EXISTS)
            self.assertEqual(await store.read_block(block.block_hash), block.to_bytes())

    def test_invalid_or_unassigned_ranges(self) -> None:
        with self.assertRaises(ValueError):
            Placement([Segment(0, 2, 0, 4, "a"), Segment(1, 3, 0, 4, "b")])
        with self.assertRaises(ValueError):
            Placement([Segment(0, 2, 0, 4, "a"), Segment(3, 5, 3, 7, "b")])
        with self.assertRaises(ValueError):
            Placement([Segment(3, 5, 0, 4, "a")])
        with self.assertRaises(LookupError):
            self.placement.endpoint_at(6)
