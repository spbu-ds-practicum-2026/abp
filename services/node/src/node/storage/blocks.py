import asyncio
import json
from bisect import bisect_right
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import grpc
from adaptix import ExtraForbid, Retort, name_mapping
from core.block import Block
from shard.generated.pmwallet.storage.v1.shard_pb2 import GetBlockRequest, PutBlockRequest
from shard.generated.pmwallet.storage.v1.shard_pb2_grpc import ShardServiceStub
from shard.service import MAX_HEIGHT, validate_block_key
from sqlalchemy import (
    CheckConstraint,
    Column,
    Computed,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Row,
    Table,
    Text,
    UniqueConstraint,
    select,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from node.allocation import AllocationConfig
from node.storage.canonical import CANONICAL_TABLES, CanonicalState
from node.storage.db import Base, sqlite_engine
from node.storage.peers import known_peers

SHARD_RPC_CONFIG = json.dumps(
    {
        "methodConfig": [
            {
                "name": [{"service": "pmwallet.storage.v1.ShardService"}],
                "timeout": "5s",
                "retryPolicy": {
                    "maxAttempts": 3,
                    "initialBackoff": "0.1s",
                    "maxBackoff": "0.5s",
                    "backoffMultiplier": 2,
                    "retryableStatusCodes": ["UNAVAILABLE"],
                },
            }
        ],
    }
)

# Durable outbox for validated bodies whose PutBlock/consider_tip has not finished.
pending_blocks = Table(
    "pending_blocks",
    Base.metadata,
    Column("block_hash", LargeBinary, primary_key=True),
    Column("payload", LargeBinary, nullable=False),
    sqlite_strict=True,
)

block_ranges = Table(
    "block_ranges",
    Base.metadata,
    Column("height_from", Integer, CheckConstraint("height_from >= 0"), primary_key=True),
    Column("height_to", Integer, CheckConstraint("height_to > height_from"), primary_key=True),
    sqlite_strict=True,
)

segment_placement = Table(
    "segment_placement",
    Base.metadata,
    Column("height_from", Integer, CheckConstraint("height_from >= 0"), primary_key=True),
    Column("height_to", Integer, CheckConstraint("height_to > height_from"), nullable=False),
    Column("range_from", Integer, nullable=False),
    Column("range_to", Integer, nullable=False),
    Column("grpc_endpoint", Text, CheckConstraint("length(grpc_endpoint) > 0"), nullable=False),
    ForeignKeyConstraint(
        ["range_from", "range_to"], [block_ranges.c.height_from, block_ranges.c.height_to]
    ),
    CheckConstraint("range_from <= height_from AND height_to <= range_to"),
    sqlite_strict=True,
)

shard_pool = Table(
    "shard_pool",
    Base.metadata,
    Column("position", Integer, CheckConstraint("position >= 0"), primary_key=True),
    Column(
        "grpc_endpoint",
        Text,
        CheckConstraint("length(grpc_endpoint) > 0"),
        nullable=False,
        unique=True,
    ),
    sqlite_strict=True,
)

allocation_policy = Table(
    "allocation_policy",
    Base.metadata,
    Column("singleton", Integer, CheckConstraint("singleton = 1"), primary_key=True),
    Column("range_size", Integer, CheckConstraint("range_size > 0"), nullable=False),
    Column("segment_size", Integer, CheckConstraint("segment_size > 0"), nullable=False),
    Column("last_shard_position", Integer, ForeignKey(shard_pool.c.position)),
    CheckConstraint("range_size % segment_size = 0"),
    sqlite_strict=True,
)

block_index = Table(
    "block_index",
    Base.metadata,
    Column("block_hash", LargeBinary, CheckConstraint("length(block_hash) = 32"), primary_key=True),
    Column("height", Integer, CheckConstraint("height >= 0"), nullable=False),
    Column("prev_hash", LargeBinary, CheckConstraint("length(prev_hash) = 32")),
    Column("parent_height", Integer, Computed("NULLIF(height, 0) - 1", persisted=True)),
    UniqueConstraint("height", "block_hash"),
    CheckConstraint("(height = 0) = (prev_hash IS NULL)"),
    ForeignKeyConstraint(
        ["parent_height", "prev_hash"], ["block_index.height", "block_index.block_hash"]
    ),
    sqlite_strict=True,
)

Index(
    "block_index_single_genesis",
    block_index.c.height,
    unique=True,
    sqlite_where=block_index.c.height == 0,
)


@dataclass(frozen=True)
class Segment:
    height_from: int
    height_to: int
    range_from: int
    range_to: int
    grpc_endpoint: str


_file_retort = Retort(recipe=[name_mapping(Segment, extra_in=ExtraForbid())])


def _segment_at(height: int, range_size: int, segment_size: int, endpoint: str) -> Segment:
    range_from = height - height % range_size
    segment_from = height - height % segment_size
    return Segment(
        segment_from,
        min(segment_from + segment_size, MAX_HEIGHT),
        range_from,
        min(range_from + range_size, MAX_HEIGHT),
        endpoint,
    )


def _check_disjoint(intervals: Iterable[tuple[int, int]]) -> None:
    previous_end = 0
    for lower, upper in sorted(intervals):
        if not (
            type(lower) is int
            and type(upper) is int
            and previous_end <= lower < upper <= MAX_HEIGHT
        ):
            raise ValueError("Интервалы высот должны быть непустыми и не пересекаться")
        previous_end = upper


class Placement:
    def __init__(self, segments: Iterable[Segment]) -> None:
        self.segments = tuple(sorted(segments, key=lambda segment: segment.height_from))
        if not self.segments:
            raise ValueError("Таблица размещения пуста")
        self.ranges = tuple(sorted({(s.range_from, s.range_to) for s in self.segments}))
        _check_disjoint(self.ranges)
        _check_disjoint((s.height_from, s.height_to) for s in self.segments)
        for segment in self.segments:
            if (
                not segment.range_from
                <= segment.height_from
                < segment.height_to
                <= segment.range_to
            ):
                raise ValueError(f"Сегмент выходит за границы своего диапазона: {segment}")
            if not isinstance(segment.grpc_endpoint, str) or not segment.grpc_endpoint.strip():
                raise ValueError("У сегмента должен быть адрес gRPC")
        self._starts = tuple(s.height_from for s in self.segments)

    @classmethod
    def from_file(cls, path: str | Path) -> Placement:
        with Path(path).open(encoding="utf-8") as file:
            return cls(_file_retort.load(json.load(file), tuple[Segment, ...]))

    def endpoint_at(self, height: int) -> str:
        index = bisect_right(self._starts, height) - 1
        if index < 0 or height >= self.segments[index].height_to:
            raise LookupError(f"Для высоты {height} не настроен сегмент")
        return self.segments[index].grpc_endpoint


class BlockStorage:
    def __init__(self, database_path: str | Path) -> None:
        self._engine = sqlite_engine(database_path)
        self._channels: dict[str, grpc.aio.Channel] = {}
        self.canonical = CanonicalState(self._engine, block_index, self.read_block)
        self.on_shard_activity: Callable[[str, str, int, str], None] | None = None

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def open(
        self,
        placement: Placement | None = None,
        *,
        allocation: AllocationConfig | None = None,
    ) -> AsyncIterator[BlockStorage]:
        try:
            await self._initialize(placement, allocation)
            yield self
        finally:
            await asyncio.gather(*(channel.close() for channel in self._channels.values()))
            self._channels.clear()
            await self._engine.dispose()

    async def _initialize(
        self,
        placement: Placement | None,
        allocation: AllocationConfig | None,
    ) -> None:
        async with self._engine.begin() as db:
            await db.exec_driver_sql("BEGIN IMMEDIATE")
            await db.run_sync(
                Base.metadata.create_all,
                tables=[
                    block_ranges,
                    segment_placement,
                    shard_pool,
                    allocation_policy,
                    block_index,
                    known_peers,
                    pending_blocks,
                    *CANONICAL_TABLES,
                ],
            )
            policy = (await db.execute(select(allocation_policy))).one_or_none()
            existing: tuple[Segment, ...] = ()
            if placement is not None or policy is None:
                result = await db.execute(
                    select(segment_placement).order_by(segment_placement.c.height_from)
                )
                existing = tuple(Segment(**row) for row in result.mappings())
                if existing:
                    Placement(existing)
            if placement is not None:
                if (existing or policy is not None) and existing != placement.segments:
                    raise ValueError("Карта отличается от сохранённой настройки размещения")
                if not existing:
                    await db.execute(
                        block_ranges.insert(),
                        [{"height_from": a, "height_to": b} for a, b in placement.ranges],
                    )
                    await db.execute(
                        segment_placement.insert(), [asdict(s) for s in placement.segments]
                    )
                    existing = placement.segments
            if allocation is not None:
                await self._configure_allocation(db, allocation, policy, existing)
            elif policy is None and not existing:
                raise ValueError("Первый запуск требует настройки выделения или карты размещения")

    @staticmethod
    async def _configure_allocation(
        db: AsyncConnection,
        config: AllocationConfig,
        policy: Row | None,
        existing: tuple[Segment, ...],
    ) -> None:
        stored_endpoints = ()
        last_position = None
        if policy is not None:
            if (policy.range_size, policy.segment_size) != (config.range_size, config.segment_size):
                raise ValueError("Размеры диапазона и сегмента уже заданы в Node DB")
            stored_endpoints = tuple(
                (
                    await db.scalars(
                        select(shard_pool.c.grpc_endpoint).order_by(shard_pool.c.position)
                    )
                ).all()
            )
            if config.shard_endpoints[: len(stored_endpoints)] != stored_endpoints:
                raise ValueError("Новые адреса шардов можно добавлять только в конец списка")
        elif existing:
            for segment in existing:
                if segment.grpc_endpoint not in config.shard_endpoints or segment != _segment_at(
                    segment.height_from,
                    config.range_size,
                    config.segment_size,
                    segment.grpc_endpoint,
                ):
                    raise ValueError("Сохранённые назначения несовместимы с настройкой выделения")
            last_position = config.shard_endpoints.index(existing[-1].grpc_endpoint)

        additions = [
            {"position": position, "grpc_endpoint": endpoint}
            for position, endpoint in enumerate(
                config.shard_endpoints[len(stored_endpoints) :], start=len(stored_endpoints)
            )
        ]
        if additions:
            await db.execute(shard_pool.insert(), additions)
        if policy is None:
            await db.execute(
                allocation_policy.insert().values(
                    singleton=1,
                    range_size=config.range_size,
                    segment_size=config.segment_size,
                    last_shard_position=last_position,
                )
            )

    @staticmethod
    async def _assigned_endpoint(db: AsyncConnection, height: int) -> str | None:
        row = (
            await db.execute(
                select(segment_placement.c.height_to, segment_placement.c.grpc_endpoint)
                .where(segment_placement.c.height_from <= height)
                .order_by(segment_placement.c.height_from.desc())
                .limit(1)
            )
        ).one_or_none()
        if row is not None and height < row.height_to:
            return row.grpc_endpoint
        return None

    async def _allocate_endpoint(self, height: int) -> str:
        async with self._engine.begin() as db:
            await db.exec_driver_sql("BEGIN IMMEDIATE")
            endpoint = await self._assigned_endpoint(db, height)
            if endpoint is not None:
                return endpoint
            policy = (await db.execute(select(allocation_policy))).one_or_none()
            if policy is None or height >= MAX_HEIGHT:
                raise LookupError(f"Для высоты {height} не настроен сегмент")
            endpoints = (
                await db.scalars(select(shard_pool.c.grpc_endpoint).order_by(shard_pool.c.position))
            ).all()
            last_position = policy.last_shard_position
            position = 0 if last_position is None else (last_position + 1) % len(endpoints)
            endpoint = endpoints[position]
            segment = _segment_at(height, policy.range_size, policy.segment_size, endpoint)
            await db.execute(
                insert(block_ranges)
                .values(height_from=segment.range_from, height_to=segment.range_to)
                .on_conflict_do_nothing(
                    index_elements=[block_ranges.c.height_from, block_ranges.c.height_to]
                )
            )
            await db.execute(segment_placement.insert().values(**asdict(segment)))
            await db.execute(allocation_policy.update().values(last_shard_position=position))
        return endpoint

    def _shard_for_endpoint(self, endpoint: str) -> ShardServiceStub:
        if endpoint not in self._channels:
            self._channels[endpoint] = grpc.aio.insecure_channel(
                endpoint,
                options=(("grpc.service_config", SHARD_RPC_CONFIG),),
            )
        return ShardServiceStub(self._channels[endpoint])

    async def save_validated_block(self, block: Block) -> None:
        """Publish the local index entry after the shard commits the block payload."""
        height = block.header.height
        block_hash = block.block_hash
        validate_block_key(height, block_hash)
        parent = bytes.fromhex(block.header.prev_hash) if height else None
        async with self._engine.connect() as db:
            endpoint = await self._assigned_endpoint(db, height)
        if endpoint is None:
            endpoint = await self._allocate_endpoint(height)
        await self._shard_for_endpoint(endpoint).PutBlock(
            PutBlockRequest(height=height, block_hash=block_hash, payload=block.to_bytes())
        )
        if self.on_shard_activity:
            self.on_shard_activity(endpoint, "PutBlock", height, block_hash.hex())
        async with self._engine.begin() as db:
            await db.execute(
                insert(block_index)
                .values(block_hash=block_hash, height=height, prev_hash=parent)
                .on_conflict_do_nothing(index_elements=[block_index.c.block_hash])
            )

    async def read_block(self, block_hash: bytes) -> bytes | None:
        """Return the serialized block for a hash published in the local index."""
        async with self._engine.connect() as db:
            height = await db.scalar(
                select(block_index.c.height).where(block_index.c.block_hash == block_hash)
            )
            if height is None:
                return None
            endpoint = await self._assigned_endpoint(db, height)
        if endpoint is None:
            raise LookupError(f"Для высоты {height} не настроен сегмент")
        response = await self._shard_for_endpoint(endpoint).GetBlock(
            GetBlockRequest(height=height, block_hash=block_hash)
        )
        if self.on_shard_activity:
            self.on_shard_activity(endpoint, "GetBlock", height, block_hash.hex())
        return response.payload

    async def shard_summary(self) -> list[dict]:
        """Return configured shard endpoints, assigned height segments, and stored block counts."""
        async with self._engine.connect() as db:
            pool = list(
                (
                    await db.scalars(
                        select(shard_pool.c.grpc_endpoint).order_by(shard_pool.c.position)
                    )
                ).all()
            )
            segments = list(
                (
                    await db.execute(
                        select(
                            segment_placement.c.height_from,
                            segment_placement.c.height_to,
                            segment_placement.c.grpc_endpoint,
                        ).order_by(segment_placement.c.height_from)
                    )
                ).all()
            )
            heights = list((await db.scalars(select(block_index.c.height))).all())
            pending_count = len((await db.scalars(select(pending_blocks.c.block_hash))).all())
        endpoints = list(dict.fromkeys([*pool, *(row.grpc_endpoint for row in segments)]))
        by_endpoint: dict[str, dict] = {
            ep: {"endpoint": ep, "segments": [], "blocks": 0, "pending": pending_count}
            for ep in endpoints
        }
        intervals: list[tuple[int, int, str]] = []
        for row in segments:
            by_endpoint[row.grpc_endpoint]["segments"].append(
                f"{row.height_from}–{row.height_to - 1}"
            )
            intervals.append((row.height_from, row.height_to, row.grpc_endpoint))
        starts = [item[0] for item in intervals]
        for height in heights:
            idx = bisect_right(starts, height) - 1
            if idx >= 0 and height < intervals[idx][1]:
                by_endpoint[intervals[idx][2]]["blocks"] += 1
        return list(by_endpoint.values())
