from time import monotonic, process_time

import grpc
import structlog
from adaptix.conversion import allow_unlinked_optional, get_converter, link
from core.errors import InsufficientFundsError
from core.transaction import Transaction
from grpclib import GRPCError
from grpclib.const import Status

from node.grpc.generated.pmwallet.v1 import (
    BlockSummary,
    GetBalanceRequest,
    GetBalanceResponse,
    GetMiningProgressRequest,
    GetMiningProgressResponse,
    GetNodeStatsRequest,
    GetNodeStatsResponse,
    GetTransactionStatusRequest,
    GetTransactionStatusResponse,
    ListBlocksRequest,
    ListBlocksResponse,
    ListTransactionsRequest,
    ListTransactionsResponse,
    MiningProgress,
    NodeServiceBase,
    PrepareTransactionRequest,
    PrepareTransactionResponse,
    SubmitTransactionRequest,
    SubmitTransactionResponse,
    TransactionSummary,
)
from node.grpc.generated.pmwallet.v1 import (
    Transaction as TransactionMessage,
)
from node.grpc.generated.pmwallet.v1 import (
    TransactionStatus as RpcTransactionStatus,
)
from node.store import NodeStore

log = structlog.get_logger("node.grpc.access")


transaction_from_message = get_converter(
    TransactionMessage,
    Transaction,
    recipe=[
        link("previous_tx_id", "previous_tx_id", coercer=bytes.hex),
        allow_unlinked_optional(),
    ],
)
transaction_to_message = get_converter(
    Transaction,
    TransactionMessage,
    recipe=[link("previous_tx_id", "previous_tx_id", coercer=bytes.fromhex)],
)


class NodeService(NodeServiceBase):
    def __init__(self, store: NodeStore) -> None:
        self._store = store
        self._cpu_sample = (monotonic(), process_time())
        self._cpu_percent: float | None = None
        self._rate_tip: bytes | None = None
        self._block_rate: float | None = None

    async def get_mining_progress(
        self, message: GetMiningProgressRequest
    ) -> GetMiningProgressResponse:
        active = {
            address: data
            for address, data in self._store.mining_progress.items()
            if monotonic() - data[4] < 5
        }
        return GetMiningProgressResponse(
            miners=[
                MiningProgress(
                    miner_address=address,
                    height=height,
                    nonce=nonce,
                    hash=digest,
                    attempts=attempts,
                )
                for address, (height, nonce, digest, attempts, _) in active.items()
            ]
        )

    async def list_blocks(self, message: ListBlocksRequest) -> ListBlocksResponse:
        tip = await self._store.get_tip_header()
        offset = min(message.offset, tip.height + 1)
        limit = min(message.limit or 20, 100)
        heights = list(range(tip.height - offset, max(-1, tip.height - offset - limit - 1), -1))
        hashes = await self._store.canonical_hashes_at(heights)
        blocks = []
        for height in heights:
            digest = hashes.get(height)
            if digest is None:
                continue
            block = await self._store.read_block(digest, emit_activity=False)
            if block is None:
                raise GRPCError(Status.UNAVAILABLE, f"Block {height} is unavailable on its shard")
            blocks.append(
                BlockSummary(
                    height=height,
                    hash=digest.hex(),
                    previous_hash=block.header.prev_hash,
                    nonce=block.header.nonce,
                    timestamp=block.header.timestamp,
                    transactions=len(block.transactions),
                )
            )
        return ListBlocksResponse(blocks=blocks, has_more=offset + len(heights) <= tip.height)

    async def get_node_stats(self, message: GetNodeStatsRequest) -> GetNodeStatsResponse:
        now = monotonic()
        elapsed = now - self._cpu_sample[0]
        if elapsed >= 0.25:
            cpu = process_time()
            self._cpu_percent = 100 * (cpu - self._cpu_sample[1]) / elapsed
            self._cpu_sample = (now, cpu)

        tip = await self._store.get_tip_header()
        tip_hash = tip.block_hash
        if self._rate_tip != tip_hash:
            rate = None
            sample_complete = tip.height <= 1
            if tip.height > 1:
                first_height = max(1, tip.height - 11)
                hashes = await self._store.canonical_hashes_at([first_height, tip.height])
                if first_height in hashes and hashes.get(tip.height) == tip_hash:
                    try:
                        first = await self._store.read_block(
                            hashes[first_height], emit_activity=False
                        )
                    except OSError, LookupError, grpc.aio.AioRpcError:
                        first = None
                    sample_complete = first is not None
                    if (
                        first is not None
                        and (seconds := tip.timestamp - first.header.timestamp) > 0
                    ):
                        rate = 60 * (tip.height - first_height) / seconds
            self._block_rate = rate
            self._rate_tip = tip_hash if sample_complete else None
        return GetNodeStatsResponse(
            block_height=tip.height,
            cpu_percent=self._cpu_percent,
            blocks_per_minute=self._block_rate,
        )

    async def list_transactions(self, message: ListTransactionsRequest) -> ListTransactionsResponse:
        limit = min(message.limit or 50, 100)
        rows = await self._store.list_transactions(message.offset, limit + 1)
        return ListTransactionsResponse(
            transactions=[
                TransactionSummary(
                    tx_id=tx_id,
                    status=RpcTransactionStatus[status.name],
                    confirmations=confirmations,
                    block_height=height,
                    sender=sender,
                    recipients=list(recipients),
                )
                for tx_id, status, confirmations, height, sender, recipients in rows[:limit]
            ],
            has_more=len(rows) > limit,
        )

    async def get_balance(self, message: GetBalanceRequest) -> GetBalanceResponse:
        try:
            balance, height = await self._store.get_balance(message.address)
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error
        except OverflowError as error:
            raise GRPCError(Status.OUT_OF_RANGE, str(error)) from error
        return GetBalanceResponse(balance=balance, block_height=height)

    async def prepare_transaction(
        self, message: PrepareTransactionRequest
    ) -> PrepareTransactionResponse:
        try:
            unsigned_transaction = await self._store.prepare_transaction(
                message.sender_public_key,
                message.recipient_address,
                message.amount,
            )
        except InsufficientFundsError as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error
        return PrepareTransactionResponse(
            unsigned_transaction=transaction_to_message(unsigned_transaction)
        )

    async def submit_transaction(
        self, message: SubmitTransactionRequest
    ) -> SubmitTransactionResponse:
        try:
            if message.signed_transaction is None:
                raise ValueError("Не передана подписанная транзакция")
            transaction = transaction_from_message(message.signed_transaction)
            tx_id = await self._store.submit_transaction(transaction)
        except InsufficientFundsError as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error

        log.info("Transaction accepted into mempool", tx_id=tx_id)
        return SubmitTransactionResponse(tx_id=tx_id)

    async def get_transaction_status(
        self, message: GetTransactionStatusRequest
    ) -> GetTransactionStatusResponse:
        try:
            status, confirmations = await self._store.get_transaction_status(message.tx_id)
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error
        return GetTransactionStatusResponse(
            status=RpcTransactionStatus[status.name],
            confirmations=confirmations,
        )
