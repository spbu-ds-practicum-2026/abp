import asyncio
import hashlib
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import grpc
from adaptix.load_error import LoadError
from core.block import Block, BlockHeader, calculate_merkle_root
from core.transaction import Transaction, TxOutput
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dishka import make_async_container
from node.config import NodeConfig
from node.di import NodeProvider
from node.grpc.generated.pmwallet.v1 import (
    GetBalanceRequest,
    GetTransactionStatusRequest,
    NodeServiceStub,
    PrepareTransactionRequest,
    SubmitTransactionRequest,
    TransactionStatus,
)
from node.grpc.server import NodeGrpcServer
from node.grpc.service import NodeService, transaction_from_message, transaction_to_message
from node.store import NodeStore
from shard.service import shard_server


class TransactionsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.key = Ed25519PrivateKey.generate()
        self.public_key = self.key.public_key().public_bytes_raw()
        self.sender = hashlib.sha256(self.public_key).hexdigest()
        self.recipient = "ab" * 32
        directory = Path(self.directory.name)
        genesis_file = directory / "genesis.json"
        genesis_file.write_text(json.dumps({self.sender: 100}), encoding="utf-8")
        endpoint = f"unix:{directory / 'blocks.sock'}"
        allocation_file = directory / "allocation.json"
        allocation_file.write_text(
            json.dumps({"range_size": 4, "segment_size": 2, "shard_endpoints": [endpoint]}),
            encoding="utf-8",
        )
        await self.enterAsyncContext(shard_server(directory / "blocks.db", endpoint))
        self.config = NodeConfig(
            database_path=str(directory / "node.db"),
            genesis_file=str(genesis_file),
            genesis_difficulty_bits=0,
            allocation_file=str(allocation_file),
            local_shard_port=0,
        )

    @asynccontextmanager
    async def _node(self, config: NodeConfig):
        async with make_async_container(NodeProvider(config)) as container:
            store = await container.get(NodeStore)
            server = NodeGrpcServer([await container.get(NodeService)])
            socket_path = str(Path(self.directory.name) / f"grpc-{id(server)}.sock")
            await server.start(path=socket_path)
            async with server, grpc.aio.insecure_channel(f"unix:{socket_path}") as channel:
                yield store, NodeServiceStub(channel)

    async def _prepare(self, stub: NodeServiceStub, amount: int) -> Transaction:
        response = await stub.prepare_transaction(
            PrepareTransactionRequest(
                sender_public_key=self.public_key, recipient_address=self.recipient, amount=amount
            )
        )
        transaction = transaction_from_message(response.unsigned_transaction)
        signature = self.key.sign(transaction.signing_bytes())
        return replace(
            transaction,
            inputs=tuple(replace(item, signature=signature) for item in transaction.inputs),
        )

    @staticmethod
    def _request(transaction: Transaction) -> SubmitTransactionRequest:
        return SubmitTransactionRequest(signed_transaction=transaction_to_message(transaction))

    @staticmethod
    def _block(tip: BlockHeader, *transactions: Transaction) -> Block:
        height = tip.height + 1
        coinbase = Transaction((), (TxOutput("cd" * 32, 50),), coinbase_height=height)
        transactions = (coinbase, *transactions)
        header = BlockHeader(
            height,
            tip.block_hash.hex(),
            calculate_merkle_root(transactions),
            tip.timestamp + 1,
            tip.difficulty_bits,
            0,
        )
        return Block(header, transactions)

    async def test_genesis_json_rejects_invalid_addresses_and_amounts(self) -> None:
        path = Path(self.directory.name) / "invalid-genesis.json"
        async with self._node(self.config) as (store, _):
            for allocations in (
                {"AB" * 32: 100},
                {self.sender: "100"},
                {self.sender: True},
                {self.sender: 0},
                {self.sender: 1 << 64},
                [],
            ):
                path.write_text(json.dumps(allocations), encoding="utf-8")
                with self.subTest(allocations=allocations), self.assertRaises(LoadError):
                    await store.initialize(0, str(path))
            self.assertEqual(await store.get_balance(bytes.fromhex(self.sender)), (100, 0))

    async def test_rpc_transaction_is_restored_by_resubmission_after_restart(self) -> None:
        async with self._node(self.config) as (store, stub):
            balance = await stub.get_balance(GetBalanceRequest(address=bytes.fromhex(self.sender)))
            self.assertEqual((balance.balance, balance.block_height), (100, 0))
            transaction = await self._prepare(stub, 40)
            self.assertEqual(
                [(output.recipient, output.amount) for output in transaction.outputs],
                [(self.recipient, 40), (self.sender, 60)],
            )
            bad = replace(
                transaction, inputs=(replace(transaction.inputs[0], signature=b"x" * 64),)
            )
            with self.assertRaises(grpc.aio.AioRpcError) as error:
                await stub.submit_transaction(self._request(bad))
            self.assertEqual(error.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
            self.assertEqual(await store.pending_transactions(), ())

            response = await stub.submit_transaction(self._request(transaction))
            self.assertEqual(response.tx_id, transaction.tx_id)

        restart_config = replace(self.config, genesis_file=None, allocation_file=None)
        request = GetTransactionStatusRequest(tx_id=transaction.tx_id)
        async with self._node(restart_config) as (store, stub):
            self.assertEqual(
                (await stub.get_transaction_status(request)).status, TransactionStatus.NOT_FOUND
            )
            self.assertEqual(await store.pending_transactions(), ())
            self.assertEqual(
                (await stub.submit_transaction(self._request(transaction))).tx_id, request.tx_id
            )
            self.assertEqual(await store.pending_transactions(), (transaction,))
            with self.assertRaises(grpc.aio.AioRpcError) as error:
                await self._prepare(stub, 1)
            self.assertEqual(error.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)

            block = self._block(await store.get_tip_header(), transaction)
            await store.append_validated_block(block)
            confirmed = await stub.get_transaction_status(request)
            self.assertEqual(
                (confirmed.status, confirmed.confirmations), (TransactionStatus.CONFIRMED, 1)
            )
            self.assertEqual(await store.pending_transactions(), ())
            self.assertEqual(
                (await stub.submit_transaction(self._request(transaction))).tx_id, request.tx_id
            )
            balance = await stub.get_balance(
                GetBalanceRequest(address=bytes.fromhex(self.recipient))
            )
            self.assertEqual((balance.balance, balance.block_height), (40, 1))

            block = self._block(block.header)
            await store.append_validated_block(block)
            await store.append_validated_block(self._block(block.header))

        async with self._node(restart_config) as (_, stub):
            finalized = await stub.get_transaction_status(request)
            self.assertEqual(
                (finalized.status, finalized.confirmations), (TransactionStatus.FINALIZED, 3)
            )

    async def test_parallel_double_spend_accepts_one_and_blocks_remove_conflicts(self) -> None:
        async with self._node(self.config) as (store, first):
            second = first
            transactions = (await self._prepare(first, 40), await self._prepare(second, 60))
            responses = await asyncio.gather(
                first.submit_transaction(self._request(transactions[0])),
                second.submit_transaction(self._request(transactions[1])),
                return_exceptions=True,
            )
            self.assertEqual(
                sum(isinstance(result, grpc.aio.AioRpcError) for result in responses), 1
            )
            loser = next(
                index
                for index, result in enumerate(responses)
                if isinstance(result, grpc.aio.AioRpcError)
            )
            self.assertEqual(responses[loser].code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertEqual(await store.pending_transactions(), (transactions[1 - loser],))

            block = self._block(await store.get_tip_header(), transactions[loser])
            await store.append_validated_block(block)
            self.assertEqual(await store.pending_transactions(), ())
            evicted = await second.get_transaction_status(
                GetTransactionStatusRequest(tx_id=transactions[1 - loser].tx_id)
            )
            self.assertEqual(evicted.status, TransactionStatus.REJECTED)

    async def test_transaction_list_reads_pending_memory_and_confirmed_history(self) -> None:
        async with self._node(self.config) as (store, stub):
            payment = await self._prepare(stub, 40)
            await stub.submit_transaction(self._request(payment))
            pending = await store.list_transactions(0, 10)
            self.assertEqual(
                (pending[0][0], pending[0][1].name, *pending[0][2:4]),
                (payment.tx_id, "PENDING", 0, None),
            )
            self.assertEqual(await store.list_transactions(1, 10), [])
            await store.append_validated_block(self._block(await store.get_tip_header(), payment))
            confirmed = await store.list_transactions(0, 10)
            self.assertEqual(
                (confirmed[0][0], confirmed[0][1].name, *confirmed[0][2:4]),
                (payment.tx_id, "CONFIRMED", 1, 1),
            )

    async def test_wallet_status_tracks_reorganization(self) -> None:
        async with self._node(self.config) as (store, stub):
            root = await store.get_tip_header()
            old_payment = await self._prepare(stub, 40)
            new_payment = await self._prepare(stub, 60)
            await stub.submit_transaction(self._request(old_payment))
            await store.append_validated_block(self._block(root, old_payment))
            old_request = GetTransactionStatusRequest(tx_id=old_payment.tx_id)
            self.assertEqual(
                (await stub.get_transaction_status(old_request)).status, TransactionStatus.CONFIRMED
            )

            fork = self._block(root, new_payment)
            self.assertFalse(await store.append_validated_block(fork))
            self.assertTrue(await store.append_validated_block(self._block(fork.header)))
            self.assertEqual(
                (await stub.get_transaction_status(old_request)).status, TransactionStatus.REJECTED
            )
            status = await stub.get_transaction_status(
                GetTransactionStatusRequest(tx_id=new_payment.tx_id)
            )
            self.assertEqual(
                (status.status, status.confirmations), (TransactionStatus.CONFIRMED, 2)
            )
            balance = await stub.get_balance(
                GetBalanceRequest(address=bytes.fromhex(self.recipient))
            )
            self.assertEqual((balance.balance, balance.block_height), (60, 2))

    async def test_restart_rejects_different_genesis_allocations(self) -> None:
        async with self._node(self.config):
            pass
        different = Path(self.directory.name) / "different.json"
        different.write_text(json.dumps({self.sender: 200}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Настройки genesis расходятся"):
            async with self._node(replace(self.config, genesis_file=str(different))):
                self.fail("Открылась база с другим genesis")

    async def test_get_chain_addresses_aggregates_canonical_utxos(self) -> None:
        async with self._node(self.config) as (store, stub):
            self.assertEqual(await store.get_chain_addresses(), {self.sender: 100})
            payment = await self._prepare(stub, 40)
            block1 = self._block(await store.get_tip_header(), payment)
            await store.append_validated_block(block1)
            self.assertEqual(
                await store.get_chain_addresses(),
                {self.sender: 60, self.recipient: 40, "cd" * 32: 50},
            )
            block2 = self._block(block1.header)
            await store.append_validated_block(block2)
            self.assertEqual(
                await store.get_chain_addresses(),
                {self.sender: 60, self.recipient: 40, "cd" * 32: 100},
            )
