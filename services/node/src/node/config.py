import os
import sys
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Annotated, Literal

import dature
from dature import V

from node.allocation import AllocationConfig, load_file_int
from node.p2p.address import MAX_PEERS, PeerAddress

type LogLevel = Literal["debug", "info", "warning", "error", "critical"]
Port = Annotated[int, (V >= 0) & (V <= 65535)]
NonBlank = Annotated[str, V.matches(r"\S")]
OptionalPath = Annotated[
    str | None,
    V.check(lambda path: path is None or bool(path.strip()), error_message="Path cannot be blank"),
]
PositiveFinite = Annotated[float, (V > 0) & V.check(isfinite, error_message="Must be finite")]


@dataclass
class LogConfig:
    level: LogLevel = "info"
    colors: bool = sys.stderr.isatty()
    timestamp_format: str = "%H:%M:%S"
    http_level: LogLevel | None = None
    grpc_level: LogLevel | None = None


@dataclass
class NodeConfig:
    http_host: NonBlank = "0.0.0.0"
    http_port: Port = 8000
    grpc_host: NonBlank = "0.0.0.0"
    grpc_port: Port = 5051
    database_path: NonBlank = "database.db"
    allocation: AllocationConfig | None = None
    allocation_file: OptionalPath = None
    local_shard_port: Port = 5101
    genesis_file: OptionalPath = None
    genesis_difficulty_bits: Annotated[int, (V >= 0) & (V <= 256)] = 20
    mining_host: NonBlank = "127.0.0.1"
    mining_port: Port = 5052
    node_name: str = ""
    p2p_host: NonBlank = "0.0.0.0"
    p2p_port: Port = 0
    p2p_advertise: str = ""
    p2p_seeds: str = ""
    p2p_seeds_file: str = "p2p-seeds.txt"
    telemetry_url: str = ""
    telemetry_token: str = field(default="", repr=False)
    p2p_interval: PositiveFinite = 5.0
    p2p_mempool_interval: PositiveFinite = 30.0
    log: LogConfig = field(default_factory=LogConfig)
    advertised_peer: PeerAddress | None = field(init=False, default=None)
    seed_peers: frozenset[PeerAddress] = field(init=False, default_factory=frozenset)

    @property
    def p2p_enabled(self) -> bool:
        return bool(self.p2p_port or self.seed_peers or self.p2p_seeds_file.strip())

    def __post_init__(self) -> None:
        self.node_name = self.node_name.strip()
        if self.p2p_advertise.strip():
            if self.p2p_port == 0:
                raise ValueError("P2P_PORT is required when P2P_ADVERTISE is set")
            try:
                self.advertised_peer = PeerAddress.parse(self.p2p_advertise, self.p2p_port)
            except ValueError as error:
                raise ValueError(f"Invalid P2P_ADVERTISE: {error}") from error
        if self.p2p_seeds.strip():
            try:
                seeds = {
                    PeerAddress.parse(seed, self.p2p_port)
                    for seed in self.p2p_seeds.split(",")
                    if seed.strip()
                }
            except ValueError as error:
                raise ValueError(f"Invalid P2P_SEEDS: {error}") from error
            if self.advertised_peer is not None:
                seeds.discard(self.advertised_peer)
            if len(seeds) > MAX_PEERS:
                raise ValueError(f"P2P_SEEDS can contain at most {MAX_PEERS} distinct peers")
            self.seed_peers = frozenset(seeds)


def load_config(path: str | Path | None = None) -> NodeConfig:
    file = path or os.getenv("PMWALLET_CONFIG_FILE")
    env = dature.EnvSource()
    if not file:
        return dature.load(env, schema=NodeConfig)
    source = dature.Toml10Source(file=file, type_loaders={int: load_file_int}, strict=True)
    return dature.load(source, env, schema=NodeConfig, strategy="last_wins")


config = load_config()
