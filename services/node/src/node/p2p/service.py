import asyncio
import json
import struct
from contextlib import suppress

import structlog
from core.block import Block
from core.transaction import Transaction

from node.store import NodeStore, TransactionStatus

log = structlog.get_logger("node.p2p")
MAX_FRAME = 8 * 1024 * 1024
MAX_PEERS = 32
TIMEOUT = 10


def endpoint(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("P2P endpoint must be host:port")
    return host, int(port)


async def send(writer: asyncio.StreamWriter, message: dict) -> None:
    data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > MAX_FRAME:
        raise ValueError("P2P frame too large")
    writer.write(struct.pack("!I", len(data)) + data)
    await asyncio.wait_for(writer.drain(), TIMEOUT)


async def receive(reader: asyncio.StreamReader) -> dict:
    size = struct.unpack("!I", await asyncio.wait_for(reader.readexactly(4), TIMEOUT))[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid P2P frame size")
    value = json.loads(await asyncio.wait_for(reader.readexactly(size), TIMEOUT))
    if not isinstance(value, dict):
        raise TypeError("Invalid P2P message")
    return value


class P2PService:
    def __init__(
        self,
        store: NodeStore,
        host: str,
        port: int,
        advertise: str,
        seeds: str,
        interval: float = 5,
    ) -> None:
        self.store, self.host, self.port = store, host, port
        self.advertise, self.interval = advertise, interval
        if advertise:
            endpoint(advertise)
        self.peers = set(filter(None, (item.strip() for item in seeds.split(","))))
        for peer in self.peers:
            endpoint(peer)
        if len(self.peers) > MAX_PEERS:
            raise ValueError("Too many seed peers")
        self.server = None
        self.task = None
        self.connections: set[asyncio.Task] = set()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._accept, self.host, self.port)
        self.task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self.server:
            self.server.close()
        if self.task:
            self.task.cancel()
        for task in self.connections:
            task.cancel()
        await asyncio.gather(
            *(list(self.connections) + ([self.task] if self.task else [])), return_exceptions=True
        )
        if self.server:
            await self.server.wait_closed()

    def _remember(self, address: object) -> None:
        if (
            not isinstance(address, str)
            or address == self.advertise
            or len(self.peers) >= MAX_PEERS
        ):
            return
        try:
            endpoint(address)
        except ValueError:
            return
        self.peers.add(address)

    async def _hello(self) -> dict:
        hashes = await self.store.canonical_hashes()
        return {
            "type": "hello",
            "version": 1,
            "genesis": hashes[0].hex(),
            "height": len(hashes) - 1,
            "tip": hashes[-1].hex(),
            "address": self.advertise,
        }

    async def _check_hello(self, message: dict) -> None:
        local = await self._hello()
        if (
            message.get("type") != "hello"
            or message.get("version") != 1
            or message.get("genesis") != local["genesis"]
            or type(message.get("height")) is not int
            or message["height"] < 0
        ):
            raise ValueError("Incompatible peer")
        self._remember(message.get("address"))

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if len(self.connections) >= MAX_PEERS:
            writer.close()
            await writer.wait_closed()
            return
        self.connections.add(task)
        try:
            hello = await receive(reader)
            await self._check_hello(hello)
            await send(writer, await self._hello())
            while True:
                message = await receive(reader)
                kind = message.get("type")
                if kind == "peers":
                    await send(writer, {"peers": list(self.peers)[:MAX_PEERS]})
                elif kind == "hashes":
                    hashes = await self.store.canonical_hashes()
                    heights = message.get("heights")
                    if (
                        not isinstance(heights, list)
                        or len(heights) > 64
                        or any(type(h) is not int or h < 0 for h in heights)
                    ):
                        raise ValueError("Invalid locator")
                    await send(
                        writer,
                        {"hashes": {str(h): hashes[h].hex() for h in heights if h < len(hashes)}},
                    )
                elif kind == "block":
                    height = message.get("height")
                    hashes = await self.store.canonical_hashes()
                    if type(height) is not int or not 0 < height < len(hashes):
                        raise ValueError("Invalid height")
                    block = await self.store.read_block(hashes[height])
                    await send(writer, {"block": json.loads(block.to_bytes())})
                elif kind == "inventory":
                    transactions = await self.store.pending_transactions()
                    offset = message.get("offset")
                    if type(offset) is not int or offset < 0:
                        raise ValueError("Invalid inventory offset")
                    await send(
                        writer, {"ids": [tx.tx_id for tx in transactions[offset : offset + 1024]]}
                    )
                elif kind == "transaction":
                    tx_id = message.get("id")
                    transactions = await self.store.pending_transactions()
                    tx = next((t for t in transactions if t.tx_id == tx_id), None)
                    await send(writer, {"transaction": json.loads(tx.to_bytes()) if tx else None})
                else:
                    raise ValueError("Unknown P2P message")
        except (
            OSError,
            EOFError,
            asyncio.IncompleteReadError,
            TimeoutError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
        ):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            self.connections.discard(task)

    async def _run(self) -> None:
        while True:
            peers = list(self.peers)
            results = await asyncio.gather(
                *(self._sync(peer) for peer in peers), return_exceptions=True
            )
            for peer, result in zip(peers, results, strict=True):
                if isinstance(result, Exception):
                    log.warning("Peer synchronization error", peer=peer, error=str(result))
            await asyncio.sleep(self.interval)

    async def _sync(self, peer: str) -> None:
        writer = None
        try:
            host, port = endpoint(peer)
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), TIMEOUT)
            await send(writer, await self._hello())
            hello = await receive(reader)
            await self._check_hello(hello)
            await send(writer, {"type": "peers"})
            peers = (await receive(reader)).get("peers", [])
            if isinstance(peers, list):
                for address in peers[:MAX_PEERS]:
                    self._remember(address)
            hashes = await self.store.canonical_hashes()
            if hello["height"] > len(hashes) - 1:
                heights, height, step = [], len(hashes) - 1, 1
                while height > 0 and len(heights) < 63:
                    heights.append(height)
                    height = max(0, height - step)
                    step *= 2
                heights.append(0)
                await send(writer, {"type": "hashes", "heights": heights})
                remote = (await receive(reader))["hashes"]
                common = next(h for h in heights if remote.get(str(h)) == hashes[h].hex())
                for height in range(common + 1, hello["height"] + 1):
                    await send(writer, {"type": "block", "height": height})
                    block = Block.from_bytes(json.dumps((await receive(reader))["block"]).encode())
                    if block.header.height != height:
                        raise ValueError("Unexpected block height")
                    await self.store.accept_peer_block(block)
            known = {tx.tx_id for tx in await self.store.pending_transactions()}
            offset = 0
            while True:
                await send(writer, {"type": "inventory", "offset": offset})
                ids = (await receive(reader))["ids"]
                if not isinstance(ids, list) or len(ids) > 1024:
                    raise ValueError("Invalid inventory")
                for tx_id in ids:
                    if not isinstance(tx_id, str) or len(tx_id) != 64 or tx_id in known:
                        continue
                    status, _ = await self.store.get_transaction_status(tx_id)
                    if status in (TransactionStatus.CONFIRMED, TransactionStatus.FINALIZED):
                        continue
                    await send(writer, {"type": "transaction", "id": tx_id})
                    data = (await receive(reader))["transaction"]
                    if data is None:
                        continue
                    tx = Transaction.from_dict(data)
                    if tx.tx_id != tx_id:
                        raise ValueError("Incorrect transaction id")
                    try:
                        await self.store.submit_transaction(tx)
                    except ValueError:
                        pass
                if len(ids) < 1024:
                    break
                offset += len(ids)
        except (
            OSError,
            EOFError,
            asyncio.IncompleteReadError,
            TimeoutError,
            ValueError,
            KeyError,
            StopIteration,
            TypeError,
            RecursionError,
        ) as error:
            log.debug("Peer synchronization failed", peer=peer, error=str(error))
        finally:
            if writer:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
