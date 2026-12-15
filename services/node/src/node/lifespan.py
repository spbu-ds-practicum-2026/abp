from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import structlog
from dishka import make_async_container
from fastapi import FastAPI

from node.config import config
from node.di import NodeProvider
from node.grpc.mining_service import MiningService
from node.grpc.server import NodeGrpcServer
from node.grpc.service import NodeService
from node.p2p.service import P2PService
from node.store import NodeStore

grpc_log = structlog.get_logger("node.grpc")
node_log = structlog.get_logger("node")


@asynccontextmanager
async def node_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    async with make_async_container(NodeProvider(config)) as container:
        grpc_service = await container.get(NodeService)
        mining_service = await container.get(MiningService)
        grpc_server = NodeGrpcServer([grpc_service])
        mining_server = NodeGrpcServer([mining_service])

        try:
            async with AsyncExitStack() as stack:
                try:
                    await grpc_server.start(config.grpc_host, config.grpc_port)
                    await stack.enter_async_context(grpc_server)
                    await mining_server.start(config.mining_host, config.mining_port)
                    await stack.enter_async_context(mining_server)
                except OSError:
                    grpc_log.exception("Could not start gRPC server")
                    raise SystemExit(1) from None
                grpc_log.info("Listening", address=f"{config.grpc_host}:{config.grpc_port}")
                grpc_log.info(
                    "Mining API listening", address=f"{config.mining_host}:{config.mining_port}"
                )
                if config.p2p_port:
                    if not config.p2p_advertise:
                        raise ValueError("P2P_ADVERTISE is required when P2P is enabled")
                    p2p = P2PService( # TODO: переместить в di. нет времени
                        await container.get(NodeStore),
                        config.p2p_host,
                        config.p2p_port,
                        config.p2p_advertise,
                        config.p2p_seeds,
                    )
                    await p2p.start()
                    stack.push_async_callback(p2p.close)
                    node_log.info("P2P listening", address=f"{config.p2p_host}:{config.p2p_port}")
                yield
        finally:
            node_log.info("node stopping")
