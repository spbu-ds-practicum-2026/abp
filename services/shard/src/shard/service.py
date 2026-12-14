import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import grpc
from sqlalchemy import URL, CheckConstraint, Column, Integer, LargeBinary, MetaData, Table, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import create_async_engine

from shard.generated.pmwallet.storage.v1.shard_pb2 import (
    GetBlockRequest,
    GetBlockResponse,
    PutBlockRequest,
    PutBlockResponse,
)
from shard.generated.pmwallet.storage.v1.shard_pb2_grpc import (
    ShardServiceServicer,
    add_ShardServiceServicer_to_server,
)

shard_metadata = MetaData()
blocks = Table(
    "blocks",
    shard_metadata,
    Column("height", Integer, CheckConstraint("height >= 0"), primary_key=True),
    Column("block_hash", LargeBinary, CheckConstraint("length(block_hash) = 32"), primary_key=True),
    Column("payload", LargeBinary, CheckConstraint("length(payload) > 0"), nullable=False),
    sqlite_strict=True,
)

MAX_HEIGHT = (1 << 63) - 1


def validate_block_key(height: int, block_hash: bytes) -> None:
    if type(height) is not int or not 0 <= height <= MAX_HEIGHT:
        raise ValueError("Высота блока вне диапазона SQLite INTEGER")
    if len(block_hash) != 32:
        raise ValueError("Хеш блока должен содержать 32 байта")


class ShardService(ShardServiceServicer):
    def __init__(self, database_path: str | Path) -> None:
        self._engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(database_path))
        )

    @asynccontextmanager
    async def open(self) -> AsyncIterator[ShardService]:
        try:
            async with self._engine.begin() as db:
                await db.run_sync(shard_metadata.create_all)
            yield self
        finally:
            await self._engine.dispose()

    @staticmethod
    def _select_payload(height: int, block_hash: bytes):
        return select(blocks.c.payload).where(
            blocks.c.height == height, blocks.c.block_hash == block_hash
        )

    @staticmethod
    async def _validate_key(
        height: int, block_hash: bytes, context: grpc.aio.ServicerContext
    ) -> None:
        try:
            validate_block_key(height, block_hash)
        except ValueError as error:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(error))

    async def PutBlock(
        self,
        message: PutBlockRequest,
        context: grpc.aio.ServicerContext,
    ) -> PutBlockResponse:
        await self._validate_key(message.height, message.block_hash, context)
        if not message.payload:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Пустое тело блока")

        async with self._engine.begin() as db:
            await db.execute(
                insert(blocks)
                .values(
                    height=message.height, block_hash=message.block_hash, payload=message.payload
                )
                .on_conflict_do_nothing(index_elements=[blocks.c.height, blocks.c.block_hash])
            )
            payload = await db.scalar(self._select_payload(message.height, message.block_hash))
            if payload != message.payload:
                await context.abort(
                    grpc.StatusCode.ALREADY_EXISTS, "Под этим ключом записано другое тело блока"
                )
        return PutBlockResponse()

    async def GetBlock(
        self,
        message: GetBlockRequest,
        context: grpc.aio.ServicerContext,
    ) -> GetBlockResponse:
        await self._validate_key(message.height, message.block_hash, context)
        async with self._engine.connect() as db:
            payload = await db.scalar(self._select_payload(message.height, message.block_hash))
        if payload is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, "Блок отсутствует на шарде")
        return GetBlockResponse(payload=payload)


@asynccontextmanager
async def shard_server(database: Path, endpoint: str) -> AsyncIterator[grpc.aio.Server]:
    async with ShardService(database).open() as service:
        server = grpc.aio.server()
        add_ShardServiceServicer_to_server(service, server)
        server.add_insecure_port(endpoint)
        await server.start()
        try:
            yield server
        finally:
            await server.stop(0)


async def serve(database: Path, host: str, port: int) -> None:
    async with shard_server(database, f"{host}:{port}") as server:
        await server.wait_for_termination()


def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite shard for pm-wallet block storage")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.database, args.host, args.port))
    except KeyboardInterrupt:
        pass
