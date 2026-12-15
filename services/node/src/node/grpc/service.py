import structlog
from adaptix.conversion import allow_unlinked_optional, get_converter, link
from core.errors import InsufficientFundsError
from core.transaction import Transaction
from grpclib import GRPCError
from grpclib.const import Status

from node.grpc.generated.pmwallet.v1 import (
    GetBalanceRequest,
    GetBalanceResponse,
    GetTransactionStatusRequest,
    GetTransactionStatusResponse,
    NodeServiceBase,
    PrepareTransactionRequest,
    PrepareTransactionResponse,
    SubmitTransactionRequest,
    SubmitTransactionResponse,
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
