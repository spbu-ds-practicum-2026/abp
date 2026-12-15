import asyncio
from typing import cast

from grpclib.server import Server


class NodeGrpcServer(Server):
    def close(self) -> None:
        super().close()
        cast(asyncio.Server, self._server).close_clients()
