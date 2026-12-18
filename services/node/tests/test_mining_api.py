import asyncio
import json
import socket
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import grpc
from core.block import Block, calculate_merkle_root
from core.miner import Miner
from core.transaction import Transaction, TxOutput
from dishka import make_async_container
from miner.config import MinerConfig
from miner.grpc.generated.pmwallet.mining.v1 import (
    GetBlockTemplateRequest,
    MiningServiceStub,
    SubmitMinedBlockRequest,
    WaitForTipRequest,
)
from miner.service import MinerRunner
from node.config import NodeConfig
from node.di import NodeProvider
from node.grpc.mining_service import MiningService
from node.grpc.server import NodeGrpcServer
from node.lifespan import node_lifespan
from node.mining_limits import MAX_BLOCK_TEMPLATE_BYTES
from node.store import NodeStore
from shard.service import shard_server

ADDRESS = "ab" * 32


class MiningApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shard_endpoint = f"unix:{self.root / 'shard.sock'}"
        (self.root / "allocation.json").write_text(
            json.dumps({"range_size": 4, "segment_size": 2, "shard_endpoints": [shard_endpoint]}),
            encoding="utf-8",
        )
        self.config = NodeConfig(
            database_path=str(self.root / "node.db"),
            allocation_file=str(self.root / "allocation.json"),
            local_shard_port=0,
            genesis_difficulty_bits=8,
        )
        await self.enterAsyncContext(shard_server(self.root / "blocks.db", shard_endpoint))
        container = await self.enterAsyncContext(make_async_container(NodeProvider(self.config)))
        self.store = await container.get(NodeStore)
        server = NodeGrpcServer([await container.get(MiningService)])
        socket_path = self.root / "mining.sock"
        await server.start(path=str(socket_path))
        await self.enterAsyncContext(server)
        channel = await self.enterAsyncContext(grpc.aio.insecure_channel(f"unix:{socket_path}"))
        self.stub = MiningServiceStub(channel)

    async def test_real_miner_mines_through_rpc(self) -> None:
        known_tip = (await self.store.get_tip_header()).block_hash
        watcher = asyncio.ensure_future(self.stub.wait_for_tip(WaitForTipRequest(known_tip)))
        with self.assertNoLogs("grpclib.server", level="INFO"):
            accepted = await MinerRunner(MinerConfig(ADDRESS)).mine_once(self.stub)
        self.assertTrue(accepted)
        tip = await self.store.get_tip_header()
        self.assertEqual(tip.height, 1)
        self.assertEqual((await asyncio.wait_for(watcher, 5)).tip_hash, tip.block_hash)
        self.assertEqual((await self.store.get_balance(bytes.fromhex(ADDRESS)))[0], 50)

    async def test_invalid_reward_is_rejected_before_storage(self) -> None:
        response = await self.stub.get_block_template(GetBlockTemplateRequest(ADDRESS))
        template = Block.from_bytes(response.block)
        bad_coinbase = Transaction((), (TxOutput(ADDRESS, 51),), coinbase_height=1)
        transactions = (bad_coinbase,)
        bad = Block(
            replace(template.header, tx_root=calculate_merkle_root(transactions)), transactions
        )
        await asyncio.to_thread(Miner().mine, bad)
        with self.assertRaises(grpc.aio.AioRpcError) as error:
            await self.stub.submit_mined_block(SubmitMinedBlockRequest(bad.to_bytes()))
        self.assertEqual(error.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        with closing(sqlite3.connect(self.config.database_path)) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM block_index WHERE block_hash = ?", (bad.block_hash,)
                ).fetchone()
            )

    async def test_oversized_transaction_is_not_added_to_mempool(self) -> None:
        transaction = Transaction((), (TxOutput(ADDRESS, 1),))
        with (
            patch("node.store.MAX_MEMPOOL_TRANSACTION_BYTES", 1),
            self.assertRaisesRegex(ValueError, "лимит размера"),
        ):
            await self.store.submit_transaction(transaction)
        self.assertEqual(await self.store.pending_transactions(), ())

    async def test_large_mempool_still_returns_transport_sized_template(self) -> None:
        repeated = (TxOutput(ADDRESS, 1),) * 850
        transactions = tuple(
            Transaction((), (TxOutput(ADDRESS, number), *repeated)) for number in range(1, 66)
        )
        full = Miner().build_next_block(await self.store.get_tip_block(), transactions, ADDRESS)
        self.assertGreater(len(full.to_bytes()), 4 * 1024 * 1024)
        with patch.object(self.store, "mining_transactions", return_value=transactions):
            response = await self.stub.get_block_template(GetBlockTemplateRequest(ADDRESS))
        selected = Block.from_bytes(response.block).transactions[1:]
        self.assertGreater(len(selected), 0)
        self.assertLess(len(selected), len(transactions))
        self.assertEqual(selected, transactions[: len(selected)])
        self.assertLessEqual(len(response.block), MAX_BLOCK_TEMPLATE_BYTES)

    async def test_lifespan_registers_mining_api(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = replace(
            self.config,
            grpc_host="127.0.0.1",
            grpc_port=0,
            mining_host="127.0.0.1",
            mining_port=port,
        )
        with patch("node.lifespan.config", config):
            async with (
                node_lifespan(None),
                grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel,
            ):
                response = await MiningServiceStub(channel).get_block_template(
                    GetBlockTemplateRequest(ADDRESS)
                )
                self.assertEqual(Block.from_bytes(response.block).header.height, 1)
