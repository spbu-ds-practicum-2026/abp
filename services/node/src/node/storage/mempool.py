from dataclasses import dataclass
from weakref import WeakKeyDictionary

from core.signatures import verify_ed25519
from core.transaction import Transaction, UTXOSet
from sqlalchemy import (
    CheckConstraint,
    Column,
    LargeBinary,
    Table,
    Text,
    delete,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from node.storage.db import Base

_pending: WeakKeyDictionary = WeakKeyDictionary()


def pending_ids(engine) -> list[str]:
    return list(_pending.get(engine, {}))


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
        self._engine = connection.engine
        _pending.setdefault(self._engine, {})

    @property
    def entries(self) -> dict[str, Transaction]:
        return _pending[self._engine]

    def publish(self, transactions: dict[str, Transaction]) -> None:
        _pending[self._engine] = transactions

    async def get(self, tx_id: str) -> PendingTransaction | None:
        transaction = self.entries.get(tx_id)
        return None if transaction is None else PendingTransaction(tx_id, transaction)

    async def get_all(self, limit: int | None = None) -> tuple[PendingTransaction, ...]:
        items = list(self.entries.items())[:limit]
        return tuple(PendingTransaction(tx_id, transaction) for tx_id, transaction in items)

    async def get_ids(self, offset: int, limit: int) -> tuple[str, ...]:
        return tuple(list(self.entries)[offset : offset + limit])

    async def clear_rejection(self, tx_id: bytes) -> None:
        await self._db.execute(
            delete(rejected_transactions).where(rejected_transactions.c.tx_id == tx_id)
        )

    async def reconcile(
        self,
        utxos: UTXOSet,
        confirmed: set[str],
        orphaned: list[Transaction],
    ) -> dict[str, Transaction]:
        """Rebuild the pending order against the canonical state in the caller's transaction."""
        existing = await self.get_all()
        for tx_id in confirmed:
            await self.clear_rejection(bytes.fromhex(tx_id))
        if not existing and not orphaned:
            return {}
        accepted: dict[str, Transaction] = {}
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
                await self.clear_rejection(bytes.fromhex(tx_id))
                accepted[tx_id] = transaction
        return accepted
