from collections.abc import AsyncIterator

from dishka import Provider, Scope, make_async_container, provide
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from node.config import NodeConfig, config
from node.grpc.service import NodeService
from node.storage.db import Base
from node.storage.mempool import Mempool


class NodeProvider(Provider):
    def __init__(self, config: NodeConfig) -> None:
        super().__init__()
        self._config = config

    @provide(scope=Scope.APP)
    async def engine(self) -> AsyncIterator[AsyncEngine]:
        engine = create_async_engine("sqlite+aiosqlite:///database.db")

        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def session_factory(
        self,
        engine: AsyncEngine,
    ) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(engine, expire_on_commit=False)

    @provide(scope=Scope.REQUEST)
    async def session(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    @provide(scope=Scope.APP)
    async def mempool(self, session: AsyncSession) -> Mempool:
        return Mempool(session)

    grpc_service = provide(NodeService, scope=Scope.APP)


container = make_async_container(NodeProvider(config))
