import asyncio
import logging
from threading import Event

import grpc
from core.block import Block
from core.miner import Miner

from miner.config import MinerConfig
from miner.grpc.generated.pmwallet.mining.v1 import (
    GetBlockTemplateRequest,
    MiningServiceStub,
    SubmitMinedBlockRequest,
    WaitForTipRequest,
)

log = logging.getLogger("miner")
WATCHER_DRAIN_TIMEOUT = 0.5


class MinerRunner:
    def __init__(self, config: MinerConfig) -> None:
        self._config = config
        self._miner = Miner()

    async def _watch_tip(self, stub: MiningServiceStub, known_hash: bytes) -> None:
        while True:
            response = await asyncio.wait_for(
                stub.wait_for_tip(WaitForTipRequest(known_tip_hash=known_hash)), timeout=35
            )
            if response.tip_hash != known_hash:
                return

    async def mine_once(self, stub: MiningServiceStub) -> bool:
        response = await asyncio.wait_for(
            stub.get_block_template(
                GetBlockTemplateRequest(miner_address=self._config.miner_address)
            ),
            timeout=10,
        )
        block = Block.from_bytes(response.block)
        if block.transactions[0].outputs[0].recipient != self._config.miner_address:
            raise ValueError("Нода вернула шаблон с другим адресом награды")

        stop = Event()
        work = asyncio.create_task(asyncio.to_thread(self._miner.mine, block, stop))
        watcher = asyncio.create_task(self._watch_tip(stub, bytes.fromhex(block.header.prev_hash)))
        try:
            done, _ = await asyncio.wait((work, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                await watcher
                return False
            if not await work:
                return False
            result = await asyncio.wait_for(
                stub.submit_mined_block(SubmitMinedBlockRequest(block=block.to_bytes())),
                timeout=10,
            )
            if result.canonical:
                log.info(
                    "Block mined: height=%s hash=%s", block.header.height, block.block_hash.hex()
                )
            await asyncio.wait((watcher,), timeout=WATCHER_DRAIN_TIMEOUT)
            return result.canonical
        finally:
            stop.set()
            if not watcher.done():
                watcher.cancel()
            await asyncio.gather(work, watcher, return_exceptions=True)

    async def run(self) -> None:
        async with grpc.aio.insecure_channel(self._config.node_endpoint) as channel:
            stub = MiningServiceStub(channel)
            while True:
                try:
                    await self.mine_once(stub)
                except (grpc.aio.AioRpcError, OSError, TimeoutError) as error:
                    log.warning("Node unavailable: %s", error)
                    await asyncio.sleep(1)
