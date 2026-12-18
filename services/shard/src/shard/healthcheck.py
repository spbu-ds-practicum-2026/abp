"""Read-only Docker readiness check for the shard and its SQLite database."""

import grpc

from shard.config import load_config
from shard.generated.pmwallet.storage.v1.shard_pb2 import GetBlockRequest
from shard.generated.pmwallet.storage.v1.shard_pb2_grpc import ShardServiceStub


def check(endpoint: str) -> None:
    with grpc.insecure_channel(endpoint, options=[("grpc.enable_http_proxy", 0)]) as channel:
        try:
            ShardServiceStub(channel).GetBlock(
                GetBlockRequest(height=0, block_hash=bytes(32)), timeout=4
            )
        except grpc.RpcError as error:
            # An empty shard must become ready before the node can write genesis.
            # GetBlock returns NOT_FOUND only after a successful database lookup.
            if error.code() != grpc.StatusCode.NOT_FOUND:
                raise SystemExit(
                    f"GetBlock {endpoint}: {error.code().name} ({error.details()})"
                ) from None


if __name__ == "__main__":
    check(f"127.0.0.1:{load_config().port}")
