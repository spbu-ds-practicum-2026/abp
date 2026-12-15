import json
from dataclasses import dataclass

from core.signatures import verify_ed25519
from core.transaction import Transaction, UTXOSet
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    LargeBinary,
    Table,
    Text,
    delete,
    literal_column,
    select,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from node.storage.db import Base

mempool = Table(
    "mempool",
    Base.metadata,
    Column("tx_id", Text, primary_key=True),
    Column("transaction", JSON, nullable=False),
)

rejected_transactions = Table(
    "rejected_transactions",
    Base.metadata,
    Column("tx_id", LargeBinary, CheckConstraint("length(tx_id) = 32"), primary_key=True),
    Column("reason", Text, CheckConstraint("length(reason) > 0"), nullable=False),
    sqlite_strict=True,
)


@dataclass(frozen=True)
class PendingTransaction:
    tx_id: str
    transaction: Transaction


class Mempool:
    def __init__(self, connection: AsyncConnection) -> None:
        self._db = connection

    async def get(self, tx_id: str) -> PendingTransaction | None:
        data = await self._db.scalar(select(mempool.c.transaction).where(mempool.c.tx_id == tx_id))
        return None if data is None else PendingTransaction(tx_id, Transaction.from_dict(data))

    async def get_all(self, limit: int | None = None) -> tuple[PendingTransaction, ...]:
        query = select(mempool).order_by(literal_column("rowid"))
        if limit is not None:
            query = query.limit(limit)
        rows = await self._db.execute(query)
        return tuple(PendingTransaction(tx_id, Transaction.from_dict(data)) for tx_id, data in rows)

    async def get_ids(self, offset: int, limit: int) -> tuple[str, ...]:
        ids = await self._db.scalars(
            select(mempool.c.tx_id).order_by(literal_column("rowid")).offset(offset).limit(limit)
        )
        return tuple(ids)

    async def add(self, transaction: Transaction) -> PendingTransaction:
        tx_id = transaction.tx_id
        await self._db.execute(
            mempool.insert().values(tx_id=tx_id, transaction=json.loads(transaction.to_bytes()))
        )
        await self.clear_rejection(bytes.fromhex(tx_id))
        return PendingTransaction(tx_id, transaction)

    async def remove(self, tx_id: str) -> bool:
        result = await self._db.execute(delete(mempool).where(mempool.c.tx_id == tx_id))
        return result.rowcount > 0

    async def clear_rejection(self, tx_id: bytes) -> None:
        await self._db.execute(
            delete(rejected_transactions).where(rejected_transactions.c.tx_id == tx_id)
        )

    async def reconcile(
        self,
        utxos: UTXOSet,
        confirmed: set[str],
        orphaned: list[Transaction],
    ) -> None:
        """Rebuild the pending order against the canonical state in the caller's transaction."""
        existing = await self.get_all()
        for tx_id in confirmed:
            await self.clear_rejection(bytes.fromhex(tx_id))
        if not existing and not orphaned:
            return
        await self._db.execute(delete(mempool))
        staged = UTXOSet()
        staged.outputs = utxos.outputs.copy()
        seen = confirmed.copy()
        for transaction in (*orphaned, *(row.transaction for row in existing)):
            tx_id = transaction.tx_id
            if tx_id in seen:
                continue
            seen.add(tx_id)
            try:
                staged.apply(transaction, verify_ed25519)
            except ValueError as error:
                reason = str(error)
                await self._db.execute(
                    insert(rejected_transactions)
                    .values(tx_id=bytes.fromhex(tx_id), reason=reason)
                    .on_conflict_do_update(
                        index_elements=[rejected_transactions.c.tx_id], set_={"reason": reason}
                    )
                )
            else:
                await self.add(transaction)
