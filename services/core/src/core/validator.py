from __future__ import annotations

from typing import TYPE_CHECKING

from .blockchain import Blockchain
from .transaction import Transaction, UTXOSet

if TYPE_CHECKING:
    # Для аннотации типа не нужно загружать SQLAlchemy при импорте ядра.
    from node.storage.mempool import Mempool


class Validator:
    def __init__(self, blockchain: Blockchain, mempool: Mempool) -> None:
        self.blockchain = blockchain
        self.mempool = mempool

    async def revalidate_mempool(self) -> UTXOSet:
        """Удалить недействительные tx и вернуть копию UTXO с учётом мемпула."""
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
        staged_utxos = await self.revalidate_mempool()
        if await self.mempool.get(transaction.tx_id) is not None:
            return False  # Транзакция уже в мемпуле.

        # Пробуем добавить в UTXO транзакцию( првоерка подписи и наличия выходов) 
        staged_utxos.apply(transaction, self.blockchain.verify_signature)
        await self.mempool.add(transaction)
        # Хранилище возвращает запись БД, но интерфейс валидатора остаётся bool.
        return True

    async def get_valid_transactions(self) -> tuple[Transaction, ...]:
        """Вернуть актуальные транзакции мемпула для сборки блока."""
        await self.revalidate_mempool()
        return tuple(entry.transaction for entry in await self.mempool.get_all())
