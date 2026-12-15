import sys
from dataclasses import dataclass, field
from typing import Literal

import dature

type LogLevel = Literal["debug", "info", "warning", "error", "critical"]


@dataclass
class LogConfig:
    level: LogLevel = "info"
    colors: bool = sys.stderr.isatty()
    timestamp_format: str = "%H:%M:%S"
    http_level: LogLevel | None = None
    grpc_level: LogLevel | None = None


@dataclass
class NodeConfig:
    http_host: str = "0.0.0.0"
    http_port: int = 8000
    grpc_host: str = "0.0.0.0"
    grpc_port: int = 5051
    database_path: str = "database.db"
    allocation_file: str | None = None
    local_shard_port: int = 5101
    genesis_file: str | None = None
    genesis_difficulty_bits: int = 20
    mining_host: str = "127.0.0.1"
    mining_port: int = 5052
    p2p_host: str = "0.0.0.0"
    p2p_port: int = 0
    p2p_advertise: str = ""
    p2p_seeds: str = ""
    log: LogConfig = field(default_factory=LogConfig)


def load_config() -> NodeConfig:
    return dature.load(dature.EnvSource(), schema=NodeConfig)


config = load_config()
