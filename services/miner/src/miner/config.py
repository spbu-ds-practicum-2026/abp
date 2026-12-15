from dataclasses import dataclass
from typing import Annotated

import dature
from dature import V


@dataclass
class MinerConfig:
    miner_address: Annotated[
        str,
        V.matches(
            r"^[0-9a-f]{64}$",
            error_message="MINER_ADDRESS должен быть SHA-256 в нижнем hex-регистре",
        ),
    ]
    node_endpoint: str = "127.0.0.1:5052"


def load_config() -> MinerConfig:
    return dature.load(dature.EnvSource(), schema=MinerConfig)
