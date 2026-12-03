from core.core_types import TXID
from core.transaction import Transaction
from sqlalchemy import JSON, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from node.storage.db import Base


class PendingTransaction(Base):
    __tablename__ = "mempool"

    tx_id: Mapped[TXID] = mapped_column(primary_key=True)
    transaction: Mapped[Transaction] = mapped_column(JSON)


class Mempool:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tx_id: TXID) -> PendingTransaction | None:
        return await self._session.get(PendingTransaction, tx_id)

    async def get_all(self) -> tuple[PendingTransaction, ...]:
        """Вернуть записи мемпула; транзакция находится в поле transaction."""
        result = await self._session.scalars(select(PendingTransaction))
        return tuple(result.all())

    async def add(self, transaction: Transaction) -> PendingTransaction:
        pending_transaction = PendingTransaction(tx_id=transaction.tx_id, transaction=transaction)
        async with self._session.begin():
            self._session.add(pending_transaction)
        return pending_transaction

    async def remove(self, tx_id: TXID) -> bool:
        """Удалить транзакцию, например после включения в блок"""
        async with self._session.begin():
            tr = await self.get(tx_id)

            if tr is None:
                return False
            await self._session.delete(tr)
        return True
