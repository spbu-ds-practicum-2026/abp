from weakref import WeakSet

from grpclib.protocol import H2Protocol
from grpclib.server import Server


class NodeGrpcServer(Server):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._protocols: WeakSet[H2Protocol] = WeakSet()

    def _protocol_factory(self) -> H2Protocol:
        protocol = super()._protocol_factory()
        self._protocols.add(protocol)
        return protocol

    def close(self) -> None:
        super().close()
        for protocol in self._protocols:
            if connection := getattr(protocol, "connection", None):
                connection.close()
