import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum, auto
from pathlib import Path

from adaptix import Retort, validator
from core.block import MAX_BLOCK_TRANSACTIONS, Block, BlockHeader, GenesisBlock
from core.blockchain import Blockchain, ChainState
from core.errors import InsufficientFundsError, InvalidAddressError, InvalidTransactionError
from core.signatures import verify_ed25519
from core.transaction import Transaction, TxInput, TxOutput, UTXOSet
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from node.mining_limits import MAX_MEMPOOL_TRANSACTION_BYTES
from node.p2p.address import PeerAddress
from node.storage.blocks import BlockStorage
from node.storage.canonical import (
    canonical_blocks,
    canonical_transactions,
    chain_tip,
    load_utxos,
    utxos,
)
from node.storage.mempool import Mempool, mempool, rejected_transactions
from node.storage.peers import known_peers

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
        self._tip_condition = asyncio.Condition()

    @asynccontextmanager
    async def _transaction(self, *, write: bool = False) -> AsyncIterator[AsyncConnection]:
        async with self._blocks.engine.begin() as db:
            await db.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    async def initialize(self, difficulty: int, genesis_file: str | None) -> None:
        async with self._blocks.engine.connect() as db:
            existing = await db.scalar(
                select(canonical_blocks.c.block_hash).where(canonical_blocks.c.height == 0)
            )
        if existing is not None and genesis_file is None:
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
            return
        await self._blocks.save_validated_block(genesis)
        await self._blocks.canonical.consider_tip(genesis.block_hash)

    async def append_validated_block(self, block: Block) -> bool:
        await self._blocks.save_validated_block(block)
        changed = await self._blocks.canonical.consider_tip(block.block_hash)
        if changed:
            async with self._tip_condition:
                self._tip_condition.notify_all()
        return changed

    async def submit_mined_block(self, block: Block) -> bool:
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
        payload = await self._blocks.read_block(tip_hash)
        if payload is None:
            raise RuntimeError("Тело зафиксированной вершины отсутствует")
        staged = UTXOSet()
        staged.outputs = outputs
        Blockchain(verify_ed25519).prepare_block(
            block, ChainState(Block.from_bytes(payload), staged)
        )
        return await self.append_validated_block(block)

    async def get_tip_header(self) -> BlockHeader:
        return (await self.get_tip_block()).header

    async def get_tip_block(self) -> Block:
        async with self._blocks.engine.connect() as db:
            tip = await db.scalar(
                select(canonical_blocks.c.block_hash).join(
                    chain_tip,
                    canonical_blocks.c.height == chain_tip.c.height,
                )
            )
        if tip is None:
            raise RuntimeError("Вершина цепочки не инициализирована")
        payload = await self._blocks.read_block(tip)
        if payload is None:
            raise RuntimeError("Тело зафиксированной вершины отсутствует")
        return Block.from_bytes(payload)

    async def wait_for_tip(self, known_hash: bytes, timeout: float = 30) -> bytes:
        async with self._tip_condition:
            current = (await self.get_tip_header()).block_hash
            if current != known_hash:
                return current
            try:
                await asyncio.wait_for(self._tip_condition.wait(), timeout)
            except TimeoutError:
                pass
            return (await self.get_tip_header()).block_hash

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

    async def prepare_transaction(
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
            await pool.add(transaction)
        return tx_id

    async def get_transaction_status(self, tx_id: str) -> tuple[TransactionStatus, int]:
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
            return (await db.execute(select(func.count()).select_from(mempool))).scalar_one()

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

    async def read_block(self, block_hash: bytes) -> Block | None:
        payload = await self._blocks.read_block(block_hash)
        return None if payload is None else Block.from_bytes(payload)

    async def accept_peer_block(self, block: Block) -> bool:
        if block.header.height <= 0:
            raise ValueError("Peer block must follow genesis")
        branch = []
        candidate = block
        while candidate.header.height > 0:
            branch.append(candidate)
            parent = await self.read_block(bytes.fromhex(candidate.header.prev_hash))
            if parent is None:
                raise ValueError("Unknown block parent")
            if parent.header.height + 1 != candidate.header.height:
                raise ValueError("Invalid block height")
            candidate = parent

        genesis = candidate
        if genesis.block_hash != (await self.canonical_hashes_at([0])).get(0):
            raise ValueError("Different genesis")
        initial_utxos = genesis.initial_utxos
        if initial_utxos is None:
            raise ValueError("Genesis has no initial state")
        state = ChainState(genesis, initial_utxos)
        validator = Blockchain(verify_ed25519)
        for candidate in reversed(branch):
            update = validator.prepare_block(candidate, state)
            if update is None:
                raise ValueError("Invalid branch")
            state = ChainState(candidate, update.utxos)
        return await self.append_validated_block(block)
