import asyncio
import re
from collections.abc import Callable
from time import monotonic

import grpc
import structlog
from core.block import Block
from core.miner import Miner
from core.transaction import Transaction
from grpclib import GRPCError
from grpclib.const import Status

from node.grpc.generated.pmwallet.mining.v1 import (
    GetBlockTemplateRequest,
    GetBlockTemplateResponse,
    MiningProgress,
    MiningServiceBase,
    ReportProgressResponse,
    SubmitMinedBlockRequest,
    SubmitMinedBlockResponse,
    WaitForTipRequest,
    WaitForTipResponse,
)
from node.mining_limits import MAX_BLOCK_TEMPLATE_BYTES
from node.store import NodeStore

log = structlog.get_logger("node.grpc.mining")


class MiningService(MiningServiceBase):
    def __init__(self, store: NodeStore) -> None:
        self._store = store
        self._miner = Miner()
        self.on_mining_activity: Callable[[str, str, int, str | None], None] | None = None

    async def report_progress(self, message: MiningProgress) -> ReportProgressResponse:
        self._store.mining_progress[message.miner_address] = (
            message.height,
            message.nonce,
            message.hash,
            message.attempts,
            monotonic(),
        )
        return ReportProgressResponse()

    def _template_payload(
        self, parent: Block, transactions: tuple[Transaction, ...], address: str
    ) -> bytes:
        empty = self._miner.build_next_block(parent, (), address)
        size = len(empty.to_bytes())
        selected = []
        for transaction in transactions:
            next_size = size + 1 + len(transaction.to_bytes())
            if next_size > MAX_BLOCK_TEMPLATE_BYTES:
                break
            selected.append(transaction)
            size = next_size
        candidate = self._miner.build_next_block(parent, tuple(selected), address)
        payload = candidate.to_bytes()
        if len(payload) > MAX_BLOCK_TEMPLATE_BYTES:
            raise ValueError("Шаблон блока превышает лимит")
        return payload

    async def get_block_template(
        self, message: GetBlockTemplateRequest
    ) -> GetBlockTemplateResponse:
        if re.fullmatch(r"[0-9a-f]{64}", message.miner_address) is None:
            raise GRPCError(Status.INVALID_ARGUMENT, "Неверный адрес майнера")
        while True:
            if await self._store.pending_write():
                raise GRPCError(Status.UNAVAILABLE, "Узел завершает запись блока")
            try:
                parent = await self._store.get_tip_block()
            except grpc.aio.AioRpcError as error:
                if error.code() == grpc.StatusCode.NOT_FOUND:
                    raise GRPCError(Status.UNAVAILABLE, "На шарде нет вершины цепочки") from error
                raise
            transactions = await self._store.mining_transactions()
            if await self._store.get_tip_hash() != parent.block_hash:
                continue
            try:
                payload = await asyncio.to_thread(
                    self._template_payload, parent, transactions, message.miner_address
                )
            except ValueError as error:
                raise GRPCError(Status.RESOURCE_EXHAUSTED, str(error)) from error
            if await self._store.get_tip_hash() == parent.block_hash:
                if self.on_mining_activity:
                    self.on_mining_activity(
                        message.miner_address,
                        "GetBlockTemplate",
                        parent.header.height + 1,
                        parent.block_hash.hex(),
                    )
                return GetBlockTemplateResponse(block=payload)

    async def wait_for_tip(self, message: WaitForTipRequest) -> WaitForTipResponse:
        if len(message.known_tip_hash) != 32:
            raise GRPCError(Status.INVALID_ARGUMENT, "Хеш вершины должен содержать 32 байта")
        return WaitForTipResponse(tip_hash=await self._store.wait_for_tip(message.known_tip_hash))

    async def submit_mined_block(
        self, message: SubmitMinedBlockRequest
    ) -> SubmitMinedBlockResponse:
        try:
            block = Block.from_bytes(message.block)
            if not block.has_valid_proof():
                raise ValueError("Блок не прошёл Proof of Work")
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error

        try:
            canonical = await self._store.submit_mined_block(block)
        except grpc.aio.AioRpcError as error:
            if error.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                raise GRPCError(Status.UNAVAILABLE, "Шард временно недоступен") from error
            raise
        except ValueError as error:
            raise GRPCError(Status.INVALID_ARGUMENT, str(error)) from error
        if self.on_mining_activity:
            miner_address = (
                block.transactions[0].outputs[0].recipient
                if block.transactions and block.transactions[0].outputs
                else ""
            )
            self.on_mining_activity(
                miner_address, "SubmitBlock", block.header.height, block.block_hash.hex()
            )
        if canonical:
            log.info(
                "Mined block accepted",
                height=block.header.height,
                block_hash=block.block_hash.hex(),
            )
        return SubmitMinedBlockResponse(canonical=canonical)
