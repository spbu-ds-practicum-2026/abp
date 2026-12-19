from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from core.block import Block, GenesisBlock
from core.blockchain import Blockchain, ChainState, ChainUpdate, Outpoint
from core.signatures import verify_ed25519
from core.transaction import Transaction, TxOutput, UTXOSet
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Table,
    UniqueConstraint,
    bindparam,
    delete,
    select,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from node.storage.db import Base
from node.storage.mempool import Mempool, rejected_transactions

type SpentOutputs = dict[Outpoint, TxOutput]

canonical_blocks = Table(
    "canonical_blocks",
    Base.metadata,
    Column("height", Integer, primary_key=True),
    Column("block_hash", LargeBinary, nullable=False),
    UniqueConstraint("height", "block_hash"),
    ForeignKeyConstraint(
        ["height", "block_hash"], ["block_index.height", "block_index.block_hash"]
    ),
    sqlite_strict=True,
)

chain_tip = Table(
    "chain_tip",
    Base.metadata,
    Column("singleton", Integer, CheckConstraint("singleton = 1"), primary_key=True),
    Column(
        "height",
        Integer,
        ForeignKey(canonical_blocks.c.height, deferrable=True, initially="DEFERRED"),
        nullable=False,
    ),
    sqlite_strict=True,
)

canonical_transactions = Table(
    "canonical_transactions",
    Base.metadata,
    Column("tx_id", LargeBinary, CheckConstraint("length(tx_id) = 32"), primary_key=True),
    Column("block_height", Integer, nullable=False),
    Column("block_hash", LargeBinary, nullable=False),
    Column("tx_position", Integer, CheckConstraint("tx_position >= 0"), nullable=False),
    UniqueConstraint("block_height", "tx_position"),
    ForeignKeyConstraint(
        ["block_height", "block_hash"],
        [canonical_blocks.c.height, canonical_blocks.c.block_hash],
        ondelete="CASCADE",
    ),
    sqlite_strict=True,
)

utxos = Table(
    "utxos",
    Base.metadata,
    Column("tx_id", LargeBinary, CheckConstraint("length(tx_id) = 32"), primary_key=True),
    Column(
        "output_index",
        Integer,
        CheckConstraint("output_index BETWEEN 0 AND 4294967295"),
        primary_key=True,
    ),
    Column("recipient", LargeBinary, CheckConstraint("length(recipient) = 32"), nullable=False),
    Column(
        "amount",
        LargeBinary,
        CheckConstraint("length(amount) = 8 AND amount <> zeroblob(8)"),
        nullable=False,
    ),
    sqlite_strict=True,
)
Index("utxos_recipient", utxos.c.recipient, utxos.c.tx_id, utxos.c.output_index)

undo_spent_outputs = Table(
    "undo_spent_outputs",
    Base.metadata,
    Column("block_height", Integer, primary_key=True),
    Column("tx_position", Integer, primary_key=True),
    Column(
        "spent_tx_id", LargeBinary, CheckConstraint("length(spent_tx_id) = 32"), primary_key=True
    ),
    Column(
        "spent_output_index",
        Integer,
        CheckConstraint("spent_output_index BETWEEN 0 AND 4294967295"),
        primary_key=True,
    ),
    Column("recipient", LargeBinary, CheckConstraint("length(recipient) = 32"), nullable=False),
    Column(
        "amount",
        LargeBinary,
        CheckConstraint("length(amount) = 8 AND amount <> zeroblob(8)"),
        nullable=False,
    ),
    ForeignKeyConstraint(
        ["block_height", "tx_position"],
        [canonical_transactions.c.block_height, canonical_transactions.c.tx_position],
        ondelete="CASCADE",
    ),
    sqlite_strict=True,
)

CANONICAL_TABLES = [
    canonical_blocks,
    chain_tip,
    canonical_transactions,
    utxos,
    undo_spent_outputs,
    rejected_transactions,
]


@dataclass(frozen=True)
class _BlockRef:
    height: int
    block_hash: bytes
    prev_hash: bytes | None


async def _tip_hash(db: AsyncConnection) -> bytes | None:
    return await db.scalar(
        select(canonical_blocks.c.block_hash).join(
            chain_tip, canonical_blocks.c.height == chain_tip.c.height
        )
    )


async def load_utxos(db: AsyncConnection) -> dict[Outpoint, TxOutput]:
    return {
        (row.tx_id.hex(), row.output_index): TxOutput(
            row.recipient.hex(), int.from_bytes(row.amount)
        )
        for row in await db.execute(select(utxos))
    }


class CanonicalState:
    def __init__(
        self,
        engine: AsyncEngine,
        block_index: Table,
        read_block: Callable[[bytes], Awaitable[bytes | None]],
    ) -> None:
        self._engine = engine
        self._index = block_index
        self._read_block = read_block

    async def snapshot(self) -> tuple[bytes | None, dict[Outpoint, TxOutput]]:
        async with self._engine.begin() as db:
            await db.exec_driver_sql("BEGIN")
            return await _tip_hash(db), await load_utxos(db)

    async def _reference(self, db: AsyncConnection, block_hash: bytes | None) -> _BlockRef:
        if block_hash is None:
            raise ValueError("У ветвей отсутствует общий предок")
        row = (
            await db.execute(
                select(
                    self._index.c.height, self._index.c.block_hash, self._index.c.prev_hash
                ).where(self._index.c.block_hash == block_hash)
            )
        ).one_or_none()
        if row is None:
            raise LookupError(f"Блок {block_hash.hex()} отсутствует в индексе")
        return _BlockRef(*row)

    async def _fork(
        self,
        db: AsyncConnection,
        current: _BlockRef,
        candidate: _BlockRef,
    ) -> tuple[_BlockRef, list[_BlockRef], list[_BlockRef]]:
        detached: list[_BlockRef] = []
        added: list[_BlockRef] = []
        while candidate.height > current.height:
            added.append(candidate)
            candidate = await self._reference(db, candidate.prev_hash)
        while current.height > candidate.height:
            detached.append(current)
            current = await self._reference(db, current.prev_hash)
        while current != candidate:
            detached.append(current)
            added.append(candidate)
            current = await self._reference(db, current.prev_hash)
            candidate = await self._reference(db, candidate.prev_hash)
        added.reverse()
        return current, detached, added

    async def _block(
        self, reference: _BlockRef, known_blocks: dict[bytes, Block] | None = None
    ) -> Block:
        if known_blocks is not None and reference.block_hash in known_blocks:
            block = known_blocks[reference.block_hash]
            if block.block_hash != reference.block_hash:
                raise ValueError("Хеш прочитанного блока расходится с индексом")
            return block
        payload = await self._read_block(reference.block_hash)
        if payload is None:
            raise LookupError(f"Тело блока {reference.block_hash.hex()} отсутствует")
        block = Block.from_bytes(payload)
        if block.block_hash != reference.block_hash:
            raise ValueError("Хеш прочитанного блока расходится с индексом")
        return block

    async def commit_batch(
        self,
        expected_tip: bytes,
        before: dict[Outpoint, TxOutput],
        after: UTXOSet,
        blocks: list[tuple[Block, tuple[SpentOutputs, ...]]],
    ) -> bool:
        """Atomically publish a prevalidated contiguous chain extension in one transaction."""
        if not blocks:
            return False
        staged = [
            (
                _BlockRef(
                    block.header.height,
                    block.block_hash,
                    bytes.fromhex(block.header.prev_hash),
                ),
                block,
                spent,
            )
            for block, spent in blocks
        ]
        final_height = staged[-1][0].height
        confirmed = {
            tx.tx_id for _, block, _ in staged for tx in block.transactions if not tx.is_coinbase
        }
        async with self._engine.begin() as db:
            await db.exec_driver_sql("BEGIN IMMEDIATE")
            if await _tip_hash(db) != expected_tip:
                return False
            await self._write_chain(db, staged, final_height)
            await self._write_utxos(db, before, after.outputs)
            pool = Mempool(db)
            pending = await pool.reconcile(after, confirmed, [])
        pool.publish(pending)
        return True

    async def consider_tip(
        self,
        block_hash: bytes,
        *,
        initial_utxos: UTXOSet | None = None,
        known_blocks: dict[bytes, Block] | None = None,
        prevalidated: tuple[bytes, dict[Outpoint, TxOutput], ChainUpdate] | None = None,
    ) -> bool:
        """Publish a stored branch with greater cumulative work after validating it against its common ancestor."""
        if (
            prevalidated is not None
            and initial_utxos is None
            and not prevalidated[2].detached
            and len(prevalidated[2].attached) == 1
            and prevalidated[2].tip.block_hash == block_hash
        ):
            expected_tip, before, update = prevalidated
            candidate_block = update.tip
            candidate_ref = _BlockRef(candidate_block.header.height, block_hash, expected_tip)
            spent = ({}, *update.undo_by_hash[block_hash.hex()])
            staged = [(candidate_ref, candidate_block, spent)]
            pending = None
            async with self._engine.begin() as db:
                await db.exec_driver_sql("BEGIN IMMEDIATE")
                if await _tip_hash(db) == expected_tip:
                    await self._write_chain(db, staged, candidate_ref.height)
                    await self._write_utxos(db, before, update.utxos.outputs)
                    pool = Mempool(db)
                    pending = await pool.reconcile(
                        update.utxos,
                        {tx.tx_id for tx in candidate_block.transactions if not tx.is_coinbase},
                        [],
                    )
            if pending is not None:
                pool.publish(pending)
                return True
        while True:
            async with self._engine.begin() as db:
                await db.exec_driver_sql("BEGIN")
                tip = await _tip_hash(db)
                candidate = await self._reference(db, block_hash)
                if tip is None:
                    if candidate.height != 0:
                        raise ValueError("Сначала нужно зафиксировать genesis-блок")
                    ancestor, detached, added = candidate, [], [candidate]
                else:
                    current = await self._reference(db, tip)
                    if candidate == current:
                        return False
                    if initial_utxos is not None:
                        raise ValueError("Начальные UTXO задаются при фиксации genesis-блока")
                    ancestor, detached, added = await self._fork(db, current, candidate)
                    if not added:
                        return False
                before = await load_utxos(db)
                undo = defaultdict(dict)
                if detached:
                    for row in await db.execute(
                        select(undo_spent_outputs).where(
                            undo_spent_outputs.c.block_height > ancestor.height
                        )
                    ):
                        undo[row.block_height, row.tx_position][
                            (row.spent_tx_id.hex(), row.spent_output_index)
                        ] = TxOutput(row.recipient.hex(), int.from_bytes(row.amount))

            working = UTXOSet()
            working.outputs = (
                initial_utxos.outputs.copy() if initial_utxos is not None else before.copy()
            )
            orphaned_blocks: list[tuple[Transaction, ...]] = []
            removed_work = 0
            for ref in detached:
                block = await self._block(ref, known_blocks)
                removed_work += block.header.block_work
                orphaned_blocks.append(block.transactions[1:])
                for position, transaction in reversed(tuple(enumerate(block.transactions))):
                    tx_id = transaction.tx_id
                    for index in range(len(transaction.outputs)):
                        working.spend(tx_id, index)
                    working.outputs.update(undo[ref.height, position])

            parent = None if tip is None else await self._block(ancestor, known_blocks)
            blockchain = Blockchain(verify_ed25519)
            staged: list[tuple[_BlockRef, Block, tuple[SpentOutputs, ...]]] = []
            for ref in added:
                block = await self._block(ref, known_blocks)
                if parent is None:
                    if block.header.prev_hash != "0" * 64 or block.transactions:
                        raise ValueError("Неверный genesis-блок")
                    committed = block.initial_utxos if isinstance(block, GenesisBlock) else None
                    if committed is not None:
                        if initial_utxos is not None and working.outputs != committed.outputs:
                            raise ValueError("Начальные UTXO расходятся с genesis-блоком")
                        working = committed
                    spent = ()
                else:
                    update = blockchain.prepare_block(block, ChainState(parent, working))
                    if update is None:
                        raise ValueError("Новая вершина должна быть выше родителя")
                    working = update.utxos
                    spent = ({}, *update.undo_by_hash[block.block_hash.hex()])
                staged.append((ref, block, spent))
                parent = block

            if detached and sum(b.header.block_work for _, b, _ in staged) <= removed_work:
                return False
            async with self._engine.begin() as db:
                await db.exec_driver_sql("BEGIN IMMEDIATE")
                if await _tip_hash(db) != tip:
                    continue
                if detached:
                    await db.execute(
                        delete(canonical_blocks).where(canonical_blocks.c.height > ancestor.height)
                    )
                await self._write_chain(db, staged, candidate.height)
                await self._write_utxos(db, before, working.outputs)
                pool = Mempool(db)
                pending = await pool.reconcile(
                    working,
                    {
                        tx.tx_id
                        for _, block, _ in staged
                        for tx in block.transactions
                        if not tx.is_coinbase
                    },
                    [tx for transactions in reversed(orphaned_blocks) for tx in transactions],
                )
            pool.publish(pending)
            return True

    @staticmethod
    async def _write_chain(
        db: AsyncConnection,
        staged: list[tuple[_BlockRef, Block, tuple[SpentOutputs, ...]]],
        height: int,
    ) -> None:
        await db.execute(
            canonical_blocks.insert(),
            [{"height": ref.height, "block_hash": ref.block_hash} for ref, _, _ in staged],
        )
        transactions = [
            {
                "tx_id": bytes.fromhex(tx.tx_id),
                "block_height": ref.height,
                "block_hash": ref.block_hash,
                "tx_position": position,
            }
            for ref, block, _ in staged
            for position, tx in enumerate(block.transactions)
        ]
        if transactions:
            await db.execute(canonical_transactions.insert(), transactions)
        undo_rows = [
            {
                "block_height": ref.height,
                "tx_position": position,
                "spent_tx_id": bytes.fromhex(tx_id),
                "spent_output_index": index,
                "recipient": bytes.fromhex(output.recipient),
                "amount": output.amount.to_bytes(8),
            }
            for ref, _, spent in staged
            for position, outputs in enumerate(spent)
            for (tx_id, index), output in outputs.items()
        ]
        if undo_rows:
            await db.execute(undo_spent_outputs.insert(), undo_rows)
        await db.execute(
            insert(chain_tip)
            .values(singleton=1, height=height)
            .on_conflict_do_update(index_elements=[chain_tip.c.singleton], set_={"height": height})
        )

    @staticmethod
    async def _write_utxos(
        db: AsyncConnection,
        before: dict[Outpoint, TxOutput],
        after: dict[Outpoint, TxOutput],
    ) -> None:
        removed = [
            {"spent_id": bytes.fromhex(tx_id), "spent_index": index}
            for tx_id, index in before.keys() - after.keys()
        ]
        if removed:
            await db.execute(
                delete(utxos).where(
                    utxos.c.tx_id == bindparam("spent_id"),
                    utxos.c.output_index == bindparam("spent_index"),
                ),
                removed,
            )
        changed = [
            {
                "tx_id": bytes.fromhex(tx_id),
                "output_index": index,
                "recipient": bytes.fromhex(output.recipient),
                "amount": output.amount.to_bytes(8),
            }
            for (tx_id, index), output in after.items()
            if output != before.get((tx_id, index))
        ]
        if changed:
            statement = insert(utxos)
            await db.execute(
                statement.on_conflict_do_update(
                    index_elements=[utxos.c.tx_id, utxos.c.output_index],
                    set_={
                        "recipient": statement.excluded.recipient,
                        "amount": statement.excluded.amount,
                    },
                ),
                changed,
            )
