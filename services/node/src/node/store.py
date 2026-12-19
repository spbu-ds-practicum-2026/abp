import asyncio
import hashlib
import json
import re
import secrets
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from enum import StrEnum, auto
from pathlib import Path

import grpc
import structlog
from adaptix import Retort, validator
from core.block import MAX_BLOCK_TRANSACTIONS, Block, BlockHeader, GenesisBlock
from core.blockchain import Blockchain, ChainState, ChainUpdate, DetachedBlock, Fork, Outpoint
from core.errors import InsufficientFundsError, InvalidAddressError, InvalidTransactionError
from core.signatures import verify_ed25519
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from sqlalchemy import func, literal, literal_column, select, union_all
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from node.mining_limits import MAX_MEMPOOL_TRANSACTION_BYTES
from node.p2p.address import PeerAddress
from node.storage.blocks import BlockStorage, block_index, pending_blocks
from node.storage.canonical import (
    canonical_blocks,
    canonical_transactions,
    chain_tip,
    load_utxos,
    undo_spent_outputs,
    utxos,
)
from node.storage.mempool import Mempool, rejected_transactions
from node.storage.peers import known_peers, node_identity

log = structlog.get_logger("node.store")
MAX_UINT64 = (1 << 64) - 1
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_genesis_retort = Retort(
    recipe=[
        validator(
            str,
            lambda address: _SHA256_HEX.fullmatch(address) is not None,
            "Expected a lowercase SHA-256 address",
        ),
        validator(int, lambda amount: 1 <= amount <= MAX_UINT64, "Expected a positive uint64"),
    ],
)


def _transient(error: grpc.aio.AioRpcError) -> bool:
    return error.code() in {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED}


class TransactionStatus(StrEnum):
    PENDING = auto()
    CONFIRMED = auto()
    FINALIZED = auto()
    REJECTED = auto()
    NOT_FOUND = auto()


def _decode_sha256_hex(value: str, label: str = "Адрес") -> bytes:
    if _SHA256_HEX.fullmatch(value) is None:
        raise InvalidAddressError(f"{label} должен быть SHA-256 в нижнем hex-регистре")
    return bytes.fromhex(value)


async def _tip_height(db: AsyncConnection) -> int:
    height = await db.scalar(select(chain_tip.c.height))
    if height is None:
        raise RuntimeError("Вершина цепочки не инициализирована")
    return height


class NodeStore:
    def __init__(self, blocks: BlockStorage) -> None:
        self._blocks = blocks
        self.mining_progress: dict[str, tuple[int, int, str, int, float]] = {}
        self._tip_condition = asyncio.Condition()
        self._commit_lock = asyncio.Lock()
        self._retry_task: asyncio.Task[None] | None = None
        self._listeners: set[Callable[[Block | Transaction], None]] = set()
        self._tip_cache: Block | None = None
        self.node_id: str | None = None

    def subscribe(self, listener: Callable[[Block | Transaction], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _publish(self, item: Block | Transaction) -> None:
        for listener in self._listeners:
            listener(item)

    async def close(self) -> None:
        if self._retry_task is not None:
            self._retry_task.cancel()
            await asyncio.gather(self._retry_task, return_exceptions=True)

    async def pending_write(self) -> bool:
        async with self._blocks.engine.connect() as db:
            return await db.scalar(select(pending_blocks.c.block_hash).limit(1)) is not None

    async def has_block(self, digest: bytes) -> bool:
        async with self._blocks.engine.connect() as db:
            return (
                await db.scalar(
                    select(block_index.c.height).where(block_index.c.block_hash == digest)
                )
                is not None
            )

    def _schedule_retry(self) -> None:
        if self._retry_task is None or self._retry_task.done():
            self._retry_task = asyncio.create_task(self._retry_pending())

    async def _retry_pending(self) -> None:
        delay = 0.25
        while True:
            await asyncio.sleep(delay)
            async with self._commit_lock:
                async with self._blocks.engine.connect() as db:
                    hashes = (
                        await db.scalars(
                            select(pending_blocks.c.block_hash).order_by(literal_column("rowid"))
                        )
                    ).all()
                if not hashes:
                    return
            for digest in hashes:
                async with self._commit_lock:
                    async with self._blocks.engine.connect() as db:
                        payload = await db.scalar(
                            select(pending_blocks.c.payload).where(
                                pending_blocks.c.block_hash == digest
                            )
                        )
                    if payload is None:
                        continue
                    try:
                        block = Block.from_bytes(payload)
                        if block.block_hash != digest:
                            raise ValueError("Pending block hash mismatch")
                        log.info(
                            "Retrying block commit",
                            height=block.header.height,
                            block_hash=digest.hex(),
                        )
                        changed = await self._commit(block)
                        log.info(
                            "Block retry completed",
                            block_hash=digest.hex(),
                            height=block.header.height,
                            canonical=changed,
                        )
                    except grpc.aio.AioRpcError as error:
                        if _transient(error):
                            continue
                        log.error(
                            "Permanent shard failure",
                            block_hash=digest.hex(),
                            code=str(error.code()),
                        )
                    except ValueError, LookupError:
                        log.exception("Invalid queued block", block_hash=digest.hex())
                    await self._dequeue(digest)
            async with self._commit_lock:
                if not await self.pending_write():
                    return
            delay = min(delay * 2, 5)

    async def _dequeue(self, digest: bytes) -> None:
        async with self._blocks.engine.begin() as db:
            await db.execute(pending_blocks.delete().where(pending_blocks.c.block_hash == digest))

    @asynccontextmanager
    async def _transaction(self, *, write: bool = False) -> AsyncIterator[AsyncConnection]:
        async with self._blocks.engine.begin() as db:
            await db.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    async def get_node_id(self) -> str:
        if self.node_id is not None:
            return self.node_id
        async with self._transaction(write=True) as db:
            existing = await db.scalar(select(node_identity.c.node_id))
            if existing is None:
                generated = secrets.token_hex(8)
                await db.execute(
                    insert(node_identity)
                    .values(singleton=1, node_id=generated)
                    .on_conflict_do_nothing()
                )
                existing = await db.scalar(select(node_identity.c.node_id))
        if existing is None:
            raise RuntimeError("Не удалось инициализировать идентификатор ноды")
        self.node_id = existing
        return existing

    async def initialize(self, difficulty: int, genesis_file: str | None) -> None:
        await self.get_node_id()
        async with self._blocks.engine.connect() as db:
            existing = await db.scalar(
                select(canonical_blocks.c.block_hash).where(canonical_blocks.c.height == 0)
            )
        if existing is not None and genesis_file is None:
            if await self.pending_write():
                self._schedule_retry()
            return
        if not 0 <= difficulty <= 256:
            raise ValueError("Сложность genesis должна быть от 0 до 256")
        initial_utxos = UTXOSet()
        if genesis_file is not None:
            data = await asyncio.to_thread(Path(genesis_file).read_text, encoding="utf-8")
            allocations = _genesis_retort.load(json.loads(data), dict[str, int])
            for address, amount in allocations.items():
                tx_id = hashlib.sha256(b"pm-wallet genesis:" + bytes.fromhex(address)).hexdigest()
                initial_utxos.add(tx_id, 0, TxOutput(address, amount))
        genesis = GenesisBlock(difficulty_bits=difficulty, initial_utxos=initial_utxos)
        if existing is not None:
            if existing != genesis.block_hash:
                raise ValueError("Настройки genesis расходятся с сохранённой цепочкой")
            if await self.pending_write():
                self._schedule_retry()
            return
        await self._blocks.save_validated_block(genesis)
        await self._blocks.canonical.consider_tip(genesis.block_hash)

    async def append_validated_block(
        self,
        block: Block,
        *,
        known_blocks: dict[bytes, Block] | None = None,
        prevalidated: tuple[bytes, dict[Outpoint, TxOutput], ChainUpdate] | None = None,
    ) -> bool:
        # Preserve the exact bytes even if the caller times out or the process restarts.
        async with self._commit_lock:
            digest = block.block_hash
            try:
                async with self._blocks.engine.begin() as db:
                    await db.execute(
                        insert(pending_blocks)
                        .values(block_hash=digest, payload=block.to_bytes())
                        .on_conflict_do_nothing()
                    )
                changed = await self._commit(
                    block, known_blocks=known_blocks, prevalidated=prevalidated
                )
                await self._dequeue(digest)
            except asyncio.CancelledError:
                self._schedule_retry()
                raise
            except grpc.aio.AioRpcError as error:
                if _transient(error):
                    self._schedule_retry()
                    log.warning(
                        "Shard unavailable, block queued",
                        height=block.header.height,
                        block_hash=digest.hex(),
                    )
                else:
                    await self._dequeue(digest)
                raise
            except ValueError, LookupError:
                await self._dequeue(digest)
                raise
            return changed

    async def _commit(
        self,
        block: Block,
        *,
        known_blocks: dict[bytes, Block] | None = None,
        prevalidated: tuple[bytes, dict[Outpoint, TxOutput], ChainUpdate] | None = None,
    ) -> bool:
        await self._blocks.save_validated_block(block)
        blocks_cache = {block.block_hash: block}
        if known_blocks:
            blocks_cache.update(known_blocks)
        changed = await self._blocks.canonical.consider_tip(
            block.block_hash, known_blocks=blocks_cache, prevalidated=prevalidated
        )
        if changed:
            self._tip_cache = block
            async with self._tip_condition:
                self._tip_condition.notify_all()
            self._publish(block)
        return changed

    async def accept_peer_batch(self, blocks: list[Block]) -> bool:
        """Validate and commit a contiguous chain extension from a peer in one batch."""
        if not blocks:
            return True
        async with self._commit_lock:
            async with self._transaction() as db:
                tip_hash = await db.scalar(
                    select(canonical_blocks.c.block_hash).join(
                        chain_tip, canonical_blocks.c.height == chain_tip.c.height
                    )
                )
                outputs = await load_utxos(db)
            if tip_hash is None:
                raise RuntimeError("Вершина цепочки не инициализирована")
            if blocks[0].header.prev_hash != tip_hash.hex():
                return False

            if self._tip_cache is not None and self._tip_cache.block_hash == tip_hash:
                parent = self._tip_cache
            else:
                payload = await self._blocks.read_block(tip_hash)
                if payload is None:
                    raise RuntimeError("Тело зафиксированной вершины отсутствует")
                parent = Block.from_bytes(payload)

            validator = Blockchain(verify_ed25519)
            working = UTXOSet()
            working.outputs = outputs.copy()
            staged: list[tuple[Block, tuple[dict[tuple[str, int], TxOutput], ...]]] = []
            for block in blocks:
                if block.header.prev_hash != parent.block_hash.hex():
                    raise ValueError("Non-contiguous block batch")
                update = validator.prepare_block(block, ChainState(parent, working))
                if update is None:
                    raise ValueError("Batch block does not extend tip")
                working = update.utxos
                staged.append((block, ({}, *update.undo_by_hash[block.block_hash.hex()])))
                parent = block

            await self._blocks.save_validated_blocks_batch(blocks)
            committed = await self._blocks.canonical.commit_batch(
                tip_hash, outputs, working, staged
            )
            if committed:
                self._tip_cache = blocks[-1]
                async with self._tip_condition:
                    self._tip_condition.notify_all()
                for block in blocks:
                    self._publish(block)
            return committed

    async def submit_mined_block(self, block: Block) -> bool:
        if await self._extend_tip(block):
            return True
        # A background retry may have completed before the miner retried its RPC.
        # Only acknowledge an exact replay of the current tip, including its body.
        _, _, tip = await self.canonical_summary()
        return tip == block.block_hash and await self._blocks.read_block(tip) == block.to_bytes()

    async def _extend_tip(self, block: Block) -> bool:
        async with self._transaction() as db:
            tip_hash = await db.scalar(
                select(canonical_blocks.c.block_hash).join(
                    chain_tip, canonical_blocks.c.height == chain_tip.c.height
                )
            )
            outputs = await load_utxos(db)
        if tip_hash is None:
            raise RuntimeError("Вершина цепочки не инициализирована")
        if block.header.prev_hash != tip_hash.hex():
            return False
        if self._tip_cache is not None and self._tip_cache.block_hash == tip_hash:
            parent = self._tip_cache
        else:
            payload = await self._blocks.read_block(tip_hash)
            if payload is None:
                raise RuntimeError("Тело зафиксированной вершины отсутствует")
            parent = Block.from_bytes(payload)
        staged = UTXOSet()
        staged.outputs = outputs.copy()
        update = Blockchain(verify_ed25519).prepare_block(block, ChainState(parent, staged))
        prevalidated = (tip_hash, outputs, update) if update is not None else None
        return await self.append_validated_block(
            block,
            known_blocks={parent.block_hash: parent, block.block_hash: block},
            prevalidated=prevalidated,
        )

    async def get_tip_hash(self) -> bytes:
        async with self._blocks.engine.connect() as db:
            tip = await db.scalar(
                select(canonical_blocks.c.block_hash).join(
                    chain_tip,
                    canonical_blocks.c.height == chain_tip.c.height,
                )
            )
        if tip is None:
            raise RuntimeError("Вершина цепочки не инициализирована")
        return tip

    async def get_tip_header(self) -> BlockHeader:
        return (await self.get_tip_block()).header

    async def restore_tip(self, block: Block, expected: bytes) -> None:
        if block.block_hash != expected:
            raise ValueError("Peer returned a different tip")
        # A duplicated final Merkle leaf can leave the root unchanged.
        if len({tx.tx_id for tx in block.transactions}) != len(block.transactions):
            raise ValueError("Duplicate transactions in restored block")
        async with self._commit_lock:
            if await self.get_tip_hash() == expected:
                await self._blocks.save_validated_block(block)
                self._tip_cache = block
                log.info("Restored missing tip from peer", height=block.header.height)

    async def get_tip_block(self) -> Block:
        tip = await self.get_tip_hash()
        payload = await self._blocks.read_block(tip)
        if payload is None:
            raise RuntimeError("Тело зафиксированной вершины отсутствует")
        return Block.from_bytes(payload)

    async def wait_for_tip(self, known_hash: bytes, timeout: float = 30) -> bytes:
        async with self._tip_condition:
            current = await self.get_tip_hash()
            if current != known_hash:
                return current
            try:
                await asyncio.wait_for(self._tip_condition.wait(), timeout)
            except TimeoutError:
                pass
            return await self.get_tip_hash()

    async def get_balance(self, address: bytes) -> tuple[int, int]:
        if len(address) != 32:
            raise InvalidAddressError("Адрес должен содержать 32 байта")
        async with self._transaction() as db:
            height = await _tip_height(db)
            amounts = await db.scalars(select(utxos.c.amount).where(utxos.c.recipient == address))
            balance = sum(int.from_bytes(amount) for amount in amounts)
        if balance > MAX_UINT64:
            raise OverflowError("Баланс превышает диапазон uint64")
        return balance, height

    async def get_chain_addresses(self) -> dict[str, int]:
        """Return balances represented by the current canonical UTXO set."""
        async with self._transaction() as db:
            rows = await db.execute(select(utxos.c.recipient, utxos.c.amount))
            balances: dict[str, int] = {}
            for recipient, amount in rows:
                address = recipient.hex()
                balances[address] = balances.get(address, 0) + int.from_bytes(amount)
        return balances

    async def prepare_transaction(
        self,
        public_key: bytes,
        recipient: str,
        amount: int,
    ) -> Transaction:
        async with self._commit_lock:
            return await self._prepare_transaction(public_key, recipient, amount)

    async def _prepare_transaction(
        self,
        public_key: bytes,
        recipient: str,
        amount: int,
    ) -> Transaction:
        if len(public_key) != 32:
            raise InvalidTransactionError("Публичный ключ Ed25519 должен содержать 32 байта")
        _decode_sha256_hex(recipient)
        if not 1 <= amount <= MAX_UINT64:
            raise InvalidTransactionError("Сумма должна быть положительным uint64")

        sender = hashlib.sha256(public_key).digest()
        async with self._transaction() as db:
            reserved = {
                (bytes.fromhex(item.previous_tx_id), item.output_index)
                for row in await Mempool(db).get_all()
                for item in row.transaction.inputs
            }
            outputs = await db.execute(
                select(utxos.c.tx_id, utxos.c.output_index, utxos.c.amount)
                .where(utxos.c.recipient == sender)
                .order_by(utxos.c.tx_id, utxos.c.output_index)
            )
            total = 0
            inputs = []
            for tx_id, index, available in outputs:
                if (tx_id, index) in reserved:
                    continue
                inputs.append(TxInput(tx_id.hex(), index, public_key, b""))
                total += int.from_bytes(available)
                if total >= amount:
                    break
        if total < amount:
            raise InsufficientFundsError("Недостаточно доступных UTXO")
        outputs = [TxOutput(recipient, amount)]
        if total > amount:
            outputs.append(TxOutput(sender.hex(), total - amount))
        return Transaction(tuple(inputs), tuple(outputs))

    async def submit_transaction(self, transaction: Transaction) -> str:
        async with self._commit_lock:
            return await self._submit_transaction(transaction)

    async def _submit_transaction(self, transaction: Transaction) -> str:
        for output in transaction.outputs:
            _decode_sha256_hex(output.recipient)
        tx_id = transaction.tx_id
        async with self._transaction(write=True) as db:
            confirmed = await db.scalar(
                select(canonical_transactions.c.tx_id).where(
                    canonical_transactions.c.tx_id == bytes.fromhex(tx_id)
                )
            )
            pool = Mempool(db)
            if confirmed is not None or await pool.get(tx_id) is not None:
                return tx_id
            if len(transaction.to_bytes()) > MAX_MEMPOOL_TRANSACTION_BYTES:
                raise InvalidTransactionError("Транзакция превышает лимит размера мемпула")
            staged = UTXOSet()
            staged.outputs = await load_utxos(db)
            pending = await pool.get_all()
            reserved = {
                (item.previous_tx_id, item.output_index)
                for row in pending
                for item in row.transaction.inputs
            }
            if any(
                (item.previous_tx_id, item.output_index) in reserved for item in transaction.inputs
            ):
                raise InsufficientFundsError("Выход уже используется транзакцией в мемпуле")
            for row in pending:
                staged.apply(row.transaction, verify_ed25519)
            staged.apply(transaction, verify_ed25519)
            await pool.clear_rejection(bytes.fromhex(tx_id))
        pool.publish({**pool.entries, tx_id: transaction})
        self._publish(transaction)
        return tx_id

    async def get_transaction_status(self, tx_id: str) -> tuple[TransactionStatus, int]:
        async with self._commit_lock:
            return await self._get_transaction_status(tx_id)

    async def _get_transaction_status(self, tx_id: str) -> tuple[TransactionStatus, int]:
        tx_hash = _decode_sha256_hex(tx_id, "Идентификатор транзакции")
        async with self._transaction() as db:
            height = await db.scalar(
                select(canonical_transactions.c.block_height).where(
                    canonical_transactions.c.tx_id == tx_hash
                )
            )
            if height is not None:
                confirmations = await _tip_height(db) - height + 1
                return (
                    TransactionStatus.FINALIZED
                    if confirmations >= 3
                    else TransactionStatus.CONFIRMED,
                    confirmations,
                )
            if await Mempool(db).get(tx_id) is not None:
                return TransactionStatus.PENDING, 0
            if (
                await db.scalar(
                    select(rejected_transactions.c.tx_id).where(
                        rejected_transactions.c.tx_id == tx_hash
                    )
                )
                is not None
            ):
                return TransactionStatus.REJECTED, 0
            return TransactionStatus.NOT_FOUND, 0

    async def pending_count(self) -> int:
        async with self._transaction() as db:
            return len(Mempool(db).entries)

    async def list_transactions(
        self, offset: int, limit: int
    ) -> list[tuple[str, TransactionStatus, int, int | None, str, tuple[str, ...]]]:
        async with self._commit_lock:
            return await self._list_transactions(offset, limit)

    async def _list_transactions(
        self, offset: int, limit: int
    ) -> list[tuple[str, TransactionStatus, int, int | None, str, tuple[str, ...]]]:
        confirmed = canonical_transactions.c
        history = union_all(
            select(
                func.lower(func.hex(confirmed.tx_id)).label("tx_id"),
                literal(1).label("source"),
                confirmed.block_height.label("height"),
                confirmed.tx_position.label("position"),
                confirmed.block_hash.label("block_hash"),
            ),
            select(
                func.lower(func.hex(rejected_transactions.c.tx_id)),
                literal(2),
                literal(0),
                literal(0),
                literal(None),
            ),
        ).subquery()
        async with self._transaction() as db:
            tip = await _tip_height(db)
            pending_rows = list(Mempool(db).entries.items())
            result = []
            for tx_id, transaction in pending_rows[offset : offset + limit]:
                sender = (
                    hashlib.sha256(transaction.inputs[0].public_key).hexdigest()
                    if transaction.inputs
                    else ""
                )
                recipients = tuple(
                    output.recipient for output in transaction.outputs if output.recipient != sender
                ) or tuple(output.recipient for output in transaction.outputs)
                result.append((tx_id, TransactionStatus.PENDING, 0, None, sender, recipients))
            remaining = limit - len(result)
            if remaining == 0:
                return result
            rows = await db.execute(
                select(history)
                .order_by(
                    history.c.source,
                    history.c.height.desc(),
                    history.c.position.desc(),
                    history.c.tx_id,
                )
                .offset(max(0, offset - len(pending_rows)))
                .limit(remaining)
            )
            for tx_id, source, height, position, block_hash in rows:
                confirmations = tip - height + 1 if source == 1 else 0
                if source == 2:
                    status = TransactionStatus.REJECTED
                else:
                    status = (
                        TransactionStatus.FINALIZED
                        if confirmations >= 3
                        else TransactionStatus.CONFIRMED
                    )
                transaction = None
                if source == 1:
                    payload = await self._blocks.read_block(block_hash, emit_activity=False)
                    if payload is not None:
                        block = Block.from_bytes(payload)
                        if position < len(block.transactions):
                            transaction = block.transactions[position]
                sender = ""
                recipients: tuple[str, ...] = ()
                if transaction is not None:
                    if transaction.inputs:
                        sender = hashlib.sha256(transaction.inputs[0].public_key).hexdigest()
                    recipients = tuple(
                        output.recipient
                        for output in transaction.outputs
                        if output.recipient != sender
                    ) or tuple(output.recipient for output in transaction.outputs)
                result.append(
                    (
                        tx_id,
                        status,
                        confirmations,
                        height if source == 1 else None,
                        sender,
                        recipients,
                    )
                )
            return result

    async def pending_transactions(self) -> tuple[Transaction, ...]:
        async with self._transaction() as db:
            return tuple(row.transaction for row in await Mempool(db).get_all())

    async def mining_transactions(self) -> tuple[Transaction, ...]:
        async with self._transaction() as db:
            return tuple(
                row.transaction for row in await Mempool(db).get_all(MAX_BLOCK_TRANSACTIONS)
            )

    async def pending_transaction(self, tx_id: str) -> Transaction | None:
        async with self._transaction() as db:
            row = await Mempool(db).get(tx_id)
            return None if row is None else row.transaction

    async def pending_transaction_ids(self, offset: int, limit: int) -> tuple[str, ...]:
        async with self._transaction() as db:
            return await Mempool(db).get_ids(offset, limit)

    async def canonical_hashes_at(self, heights: list[int]) -> dict[int, bytes]:
        async with self._transaction() as db:
            rows = await db.execute(
                select(canonical_blocks).where(canonical_blocks.c.height.in_(heights))
            )
            return {height: block_hash for height, block_hash in rows}

    async def canonical_summary(self) -> tuple[bytes, int, bytes]:
        async with self._transaction() as db:
            genesis = await db.scalar(
                select(canonical_blocks.c.block_hash).where(canonical_blocks.c.height == 0)
            )
            tip = (
                await db.execute(
                    select(canonical_blocks).order_by(canonical_blocks.c.height.desc()).limit(1)
                )
            ).one_or_none()
            if genesis is None or tip is None:
                raise RuntimeError("Вершина цепочки не инициализирована")
            return genesis, tip.height, tip.block_hash

    async def get_known_peers(self) -> tuple[PeerAddress, ...]:
        async with self._transaction() as db:
            rows = await db.execute(
                select(known_peers).order_by(known_peers.c.host, known_peers.c.port)
            )
            return tuple(PeerAddress(**row) for row in rows.mappings())

    async def remember_peer(self, peer: PeerAddress) -> None:
        async with self._transaction(write=True) as db:
            await db.execute(
                insert(known_peers).values(host=peer.host, port=peer.port).on_conflict_do_nothing()
            )

    async def read_block(self, block_hash: bytes, *, emit_activity: bool = True) -> Block | None:
        payload = await self._blocks.read_block(block_hash, emit_activity=emit_activity)
        return None if payload is None else Block.from_bytes(payload)

    async def chain_blocks(self, limit: int = 64) -> list[dict]:
        return await self._blocks.chain_blocks(limit=limit)

    async def shard_details(self, *, block_limit: int = 32) -> dict:
        return await self._blocks.shard_details(block_limit=block_limit)

    async def accept_peer_block(self, block: Block) -> bool:
        if block.header.height <= 0:
            raise ValueError("Peer block must follow genesis")
        # The canonical UTXO snapshot suffices for a direct successor. Historical
        # shards may be offline while the tip and its successor remain available.
        if await self._extend_tip(block):
            return True

        known: dict[bytes, Block] = {block.block_hash: block}
        async with self._transaction() as db:
            canonical = {
                row.height: row.block_hash
                for row in await db.execute(
                    select(canonical_blocks.c.height, canonical_blocks.c.block_hash)
                )
            }
            tip_height = await _tip_height(db)
            tip_hash = canonical[tip_height]
            outputs = await load_utxos(db)

        branch: list[Block] = []
        candidate = block
        ancestor: Block | None = None
        while candidate.header.height > 0:
            branch.append(candidate)
            parent_hash = bytes.fromhex(candidate.header.prev_hash)
            parent = await self.read_block(parent_hash)
            if parent is None:
                raise ValueError("Unknown block parent")
            if parent.header.height + 1 != candidate.header.height:
                raise ValueError("Invalid block height")
            known[parent.block_hash] = parent
            if canonical.get(parent.header.height) == parent.block_hash:
                ancestor = parent
                break
            candidate = parent

        if ancestor is None:
            genesis = candidate
            if genesis.block_hash != canonical.get(0):
                raise ValueError("Different genesis")
            ancestor = genesis

        async with self._transaction() as db:
            undo = defaultdict(dict)
            if tip_height > ancestor.header.height:
                for row in await db.execute(
                    select(undo_spent_outputs).where(
                        undo_spent_outputs.c.block_height > ancestor.header.height
                    )
                ):
                    undo[row.block_height, row.tx_position][
                        (row.spent_tx_id.hex(), row.spent_output_index)
                    ] = TxOutput(row.recipient.hex(), int.from_bytes(row.amount))

        detached: list[DetachedBlock] = []
        for height in range(tip_height, ancestor.header.height, -1):
            detached_hash = canonical[height]
            detached_block = known.get(detached_hash) or await self.read_block(detached_hash)
            if detached_block is None:
                raise ValueError("Missing canonical block for fork validation")
            known[detached_block.block_hash] = detached_block
            block_undo = tuple(
                undo[height, position] for position in range(1, len(detached_block.transactions))
            )
            detached.append(DetachedBlock(detached_block, block_undo))

        tip_block = known.get(tip_hash) or await self.read_block(tip_hash)
        if tip_block is None:
            raise RuntimeError("Тело зафиксированной вершины отсутствует")
        known[tip_block.block_hash] = tip_block

        attached_parents = tuple(reversed(branch[1:]))
        staged = UTXOSet()
        staged.outputs = outputs
        fork = Fork(ancestor, tuple(detached), attached_parents)
        Blockchain(verify_ed25519).prepare_block(block, ChainState(tip_block, staged), fork=fork)
        return await self.append_validated_block(block, known_blocks=known)
