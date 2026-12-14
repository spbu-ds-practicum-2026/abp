from __future__ import annotations

from asyncio import Lock
from typing import TYPE_CHECKING

from .block import Block
from .blockchain import Blockchain
from .transaction import Transaction, UTXOSet

if TYPE_CHECKING:
    # Для аннотации типа не нужно загружать SQLAlchemy при импорте ядра.
    from node.storage.mempool import Mempool


class Validator:
    def __init__(self, blockchain: Blockchain, mempool: Mempool) -> None:
        self.blockchain = blockchain
        self.mempool = mempool
        self._lock = Lock()

    async def accept_block(self, block: Block) -> bool:
        """Принять блок от майнера или пира. Известный блок возвращает False."""
        async with self._lock:
            height = block.header.height
            if type(height) is int and 0 <= height <= self.blockchain.tip.header.height:
                if self.blockchain.get_block(height).block_hash == block.block_hash:
                    return False

            self.blockchain.add_block(block)
            for transaction in block.transactions[1:]:
                await self.mempool.remove(transaction.tx_id)
            await self._revalidate_mempool()
            return True

    async def revalidate_mempool(self) -> UTXOSet:
        """Удалить недействительные tx и вернуть копию UTXO с учётом мемпула."""
        async with self._lock:
            return await self._revalidate_mempool()

    async def _revalidate_mempool(self) -> UTXOSet:
        # Проверяем на копии, чтобы сохранить выходы в основной цепочке.
        staged_utxos = UTXOSet()
        staged_utxos.outputs = self.blockchain.utxo_set.outputs.copy()

        # Родительская транзакция уже в мемпуле к моменту приёма зависимой.
        for entry in await self.mempool.get_all():
            transaction = entry.transaction
            try:
                staged_utxos.apply(transaction, self.blockchain.verify_signature)
            except ValueError:
                await self.mempool.remove(transaction.tx_id)

        return staged_utxos

    async def accept_transaction(self, transaction: Transaction) -> bool:
        """Добавить проверенную tx; дубликат — False, неверная tx — ValueError."""
        # Награду создаёт майнер при сборке блока, клиент не отправляет её в мемпул.
        if transaction.is_coinbase:
            raise ValueError("Coinbase нельзя отправлять в мемпул")
        async with self._lock:
            staged_utxos = await self._revalidate_mempool()
            if await self.mempool.get(transaction.tx_id) is not None:
                return False

            staged_utxos.apply(transaction, self.blockchain.verify_signature)
            await self.mempool.add(transaction)
            return True

    async def get_valid_transactions(self) -> tuple[Transaction, ...]:
        """Вернуть актуальные транзакции мемпула для сборки блока."""
        async with self._lock:
            await self._revalidate_mempool()
            return tuple(entry.transaction for entry in await self.mempool.get_all())
