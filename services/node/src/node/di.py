from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path

from dishka import Provider, Scope, provide
from shard.service import shard_server

from node.allocation import AllocationConfig
from node.config import NodeConfig
from node.grpc.mining_service import MiningService
from node.grpc.service import NodeService
from node.p2p.service import P2PService
from node.storage.blocks import BlockStorage
from node.store import NodeStore


class NodeProvider(Provider):
    def __init__(self, config: NodeConfig) -> None:
        super().__init__()
        self._config = config

    @provide(scope=Scope.APP)
    async def block_storage(self) -> AsyncIterator[BlockStorage]:
        config = self._config
        node_database = Path(config.database_path)
        async with AsyncExitStack() as stack:
            allocation = config.allocation
            if config.allocation_file is not None:
                allocation = AllocationConfig.from_file(config.allocation_file)
            elif allocation is None and config.local_shard_port:
                endpoint = f"127.0.0.1:{config.local_shard_port}"
                shard_database = node_database.with_name(f"{node_database.stem}-shard.db")
                await stack.enter_async_context(shard_server(shard_database, endpoint))
                allocation = AllocationConfig(4096, 1024, (endpoint,))
            yield await stack.enter_async_context(
                BlockStorage(node_database).open(allocation=allocation)
            )

    @provide(scope=Scope.APP)
    async def store(self, block_storage: BlockStorage) -> AsyncIterator[NodeStore]:
        store = NodeStore(block_storage)
        await store.initialize(self._config.genesis_difficulty_bits, self._config.genesis_file)
        try:
            yield store
        finally:
            await store.close()

    @provide(scope=Scope.APP)
    async def p2p_service(self, store: NodeStore) -> AsyncIterator[P2PService]:
        config = self._config
        service = P2PService(
            store,
            config.p2p_host,
            config.p2p_port or None,
            config.advertised_peer,
            config.seed_peers,
            seeds_file=config.p2p_seeds_file.strip(),
            node_id=store.node_id,
            node_name=config.node_name,
            interval=config.p2p_interval,
            mempool_interval=config.p2p_mempool_interval,
        )
        await service.start()
        try:
            yield service
        finally:
            await service.close()

    grpc_service = provide(NodeService, scope=Scope.APP)
    mining_service = provide(MiningService, scope=Scope.APP)
