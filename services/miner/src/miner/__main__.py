import asyncio
import logging

from miner.config import load_config
from miner.service import MinerRunner


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(MinerRunner(load_config()).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
