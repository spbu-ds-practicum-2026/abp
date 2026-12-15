import argparse
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import dature
from dature import V
from dature.sources.protocol import SourceProtocol

NonBlank = Annotated[str, V.matches(r"\S")]


@dataclass
class ShardConfig:
    database: NonBlank = "blocks.db"
    host: NonBlank = "127.0.0.1"
    port: Annotated[int, (V >= 0) & (V <= 65535)] = 5101


def load_config(
    *, path: str | Path | None = None, parser: argparse.ArgumentParser | None = None
) -> ShardConfig:
    file = path or os.getenv("PMWALLET_CONFIG_FILE")
    env = dature.EnvSource(prefix="SHARD_")
    if not file and parser is None:
        return dature.load(env, schema=ShardConfig)

    sources: list[SourceProtocol] = []
    if file:
        sources.append(dature.Toml10Source(file=file, strict=True))
    sources.append(env)
    if parser is not None:
        sources.append(dature.ArgparseSource(parser=parser))
    return dature.load(*sources, schema=ShardConfig, strategy="last_wins")
