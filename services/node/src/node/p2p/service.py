import asyncio
import json
import struct
from collections.abc import Iterable, Mapping
from contextlib import suppress
from typing import TypedDict, TypeGuard

import structlog
from core.block import Block
from core.errors import InvalidAddressError
from core.transaction import Transaction

from node.p2p.address import MAX_PEERS, PeerAddress
from node.store import NodeStore, TransactionStatus

log = structlog.get_logger("node.p2p")
MAX_FRAME = 8 * 1024 * 1024
IO_TIMEOUT = 10
PROTOCOL_VERSION = 1
INVENTORY_PAGE_SIZE = 1024
MAX_LOCATOR_HEIGHTS = 64
MAX_SQLITE_INTEGER = (1 << 63) - 1
FRAME_HEADER = struct.Struct("!I")

type Message = dict[str, object]


class ProtocolError(ValueError):
    pass


class HelloMessage(TypedDict):
    type: str
    version: int
    genesis: str
    height: int
    tip: str
    address: str


def _is_index(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= MAX_SQLITE_INTEGER


async def send(writer: asyncio.StreamWriter, message: Mapping[str, object]) -> None:
    data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > MAX_FRAME:
        raise ProtocolError("P2P frame too large")
    writer.write(FRAME_HEADER.pack(len(data)) + data)
    await asyncio.wait_for(writer.drain(), IO_TIMEOUT)


async def receive(reader: asyncio.StreamReader) -> Message:
    header = await asyncio.wait_for(reader.readexactly(FRAME_HEADER.size), IO_TIMEOUT)
    (size,) = FRAME_HEADER.unpack(header)
    if not 0 < size <= MAX_FRAME:
        raise ProtocolError("Invalid P2P frame size")
    payload = await asyncio.wait_for(reader.readexactly(size), IO_TIMEOUT)
    try:
        value = json.loads(payload)
    except (ValueError, RecursionError) as error:
        raise ProtocolError("Invalid P2P JSON payload") from error
    if not isinstance(value, dict):
        raise ProtocolError("Invalid P2P message")
    return value


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), IO_TIMEOUT)
    except TimeoutError:
        writer.transport.abort()
    except OSError:
        pass


class P2PService:
    def __init__(
        self,
        store: NodeStore,
        host: str,
        port: int,
        advertise: PeerAddress | None,
        seeds: Iterable[PeerAddress] = (),
        *,
        interval: float = 5.0,
    ) -> None:
        self.store = store
        self.host = host
        self.port = port
        self.advertised_peer = advertise
        self.interval = interval
        self.peers = set(seeds)
        self.server: asyncio.Server | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._peer_lock = asyncio.Lock()

    async def start(self) -> None:
        if self.server is not None:
            raise RuntimeError("P2P service is already running")
        for peer in await self.store.get_known_peers():
            if len(self.peers) >= MAX_PEERS:
                break
            if peer != self.advertised_peer:
                self.peers.add(peer)

        server = await asyncio.start_server(self._accept, self.host, self.port, start_serving=False)
        self.server = server
        try:
            await server.start_serving()
        except OSError, asyncio.CancelledError:
            await self.close()
            raise
        self._sync_task = asyncio.create_task(self._run())

    async def close(self) -> None:
        server = self.server
        if server is None:
            return
        server.close()
        # A peer may stop reading while a response is still buffered.
        server.abort_clients()

        tasks = self._connections.copy()
        if self._sync_task is not None:
            tasks.add(self._sync_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()
        self._sync_task = None
        self.server = None

    async def _remember(self, address: object) -> None:
        if not isinstance(address, str) or len(self.peers) >= MAX_PEERS:
            return
        try:
            peer = PeerAddress.parse(address, self.port)
        except ValueError:
            return
        async with self._peer_lock:
            if peer == self.advertised_peer or peer in self.peers or len(self.peers) >= MAX_PEERS:
                return
            await self.store.remember_peer(peer)
            self.peers.add(peer)

    async def _hello(self) -> HelloMessage:
        genesis, height, tip = await self.store.canonical_summary()
        return {
            "type": "hello",
            "version": PROTOCOL_VERSION,
            "genesis": genesis.hex(),
            "height": height,
            "tip": tip.hex(),
            "address": str(self.advertised_peer) if self.advertised_peer else "",
        }

    async def _check_peer_hello(self, message: Message, genesis: str) -> int:
        height = message.get("height")
        version = message.get("version")
        if (
            message.get("type") != "hello"
            or type(version) is not int
            or version != PROTOCOL_VERSION
            or message.get("genesis") != genesis
            or not _is_index(height)
        ):
            raise ProtocolError("Incompatible peer")
        await self._remember(message.get("address"))
        return height

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        server = self.server
        if server is None or not server.is_serving() or len(self._connections) >= MAX_PEERS:
            writer.close()
            return
        task = asyncio.create_task(self._serve_peer(reader, writer))
        self._connections.add(task)
        task.add_done_callback(self._connections.discard)

    async def _serve_peer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = await receive(reader)
            local = await self._hello()
            await self._check_peer_hello(hello, local["genesis"])
            await send(writer, local)
            while True:
                request = await receive(reader)
                await send(writer, await self._respond(request))
        except EOFError, OSError:
            pass
        except ProtocolError as error:
            log.debug("Invalid peer request", error=str(error))
        except Exception:
            log.exception("Could not serve peer")
        finally:
            await _close_writer(writer)

    async def _respond(self, request: Message) -> Message:
        match request.get("type"):
            case "peers":
                return {"peers": [str(peer) for peer in self.peers]}
            case "hashes":
                heights = request.get("heights")
                if (
                    not isinstance(heights, list)
                    or len(heights) > MAX_LOCATOR_HEIGHTS
                    or not all(_is_index(height) for height in heights)
                ):
                    raise ProtocolError("Invalid locator")
                hashes = await self.store.canonical_hashes_at(heights)
                return {"hashes": {str(height): digest.hex() for height, digest in hashes.items()}}
            case "block":
                height = request.get("height")
                if not _is_index(height) or height == 0:
                    raise ProtocolError("Invalid height")
                hashes = await self.store.canonical_hashes_at([height])
                block_hash = hashes.get(height)
                if block_hash is None:
                    raise ProtocolError("Invalid height")
                block = await self.store.read_block(block_hash)
                if block is None:
                    raise ProtocolError("Requested block is unavailable")
                return {"block": json.loads(block.to_bytes())}
            case "inventory":
                offset = request.get("offset")
                if not _is_index(offset):
                    raise ProtocolError("Invalid inventory offset")
                return {
                    "ids": await self.store.pending_transaction_ids(offset, INVENTORY_PAGE_SIZE)
                }
            case "transaction":
                tx_id = request.get("id")
                tx = await self.store.pending_transaction(tx_id) if isinstance(tx_id, str) else None
                return {"transaction": None if tx is None else json.loads(tx.to_bytes())}
            case _:
                raise ProtocolError("Unknown P2P message")

    async def _run(self) -> None:
        while True:
            peers = list(self.peers)
            results = await asyncio.gather(
                *(self._sync(peer) for peer in peers), return_exceptions=True
            )
            for peer, result in zip(peers, results, strict=True):
                if isinstance(result, Exception):
                    log.warning("Peer synchronization error", peer=str(peer), error=str(result))
            await asyncio.sleep(self.interval)

    async def _sync(self, peer: PeerAddress) -> None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(peer.host, peer.port), IO_TIMEOUT
            )
            try:
                local = await self._hello()
                await send(writer, local)
                remote_height = await self._check_peer_hello(
                    await receive(reader), local["genesis"]
                )

                await send(writer, {"type": "peers"})
                peers = (await receive(reader)).get("peers", [])
                if isinstance(peers, list):
                    for address in peers[:MAX_PEERS]:
                        await self._remember(address)

                if remote_height > local["height"]:
                    await self._sync_blocks(reader, writer, local["height"], remote_height)
                await self._sync_transactions(reader, writer)
            finally:
                await _close_writer(writer)
        except (EOFError, OSError, ValueError, RecursionError) as error:
            log.debug("Peer synchronization failed", peer=str(peer), error=str(error))

    async def _sync_blocks(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tip: int, remote_tip: int
    ) -> None:
        # Sample heights at exponentially increasing distances and always include genesis.
        samples = min(MAX_LOCATOR_HEIGHTS - 1, tip.bit_length())
        heights = [tip + 1 - (1 << bit) for bit in range(samples)] + [0]
        local_hashes = await self.store.canonical_hashes_at(heights)
        await send(writer, {"type": "hashes", "heights": heights})
        remote_hashes = (await receive(reader)).get("hashes")
        if not isinstance(remote_hashes, dict):
            raise ProtocolError("Invalid locator response")

        common_height = next(
            (
                height
                for height in heights
                if height in local_hashes
                and remote_hashes.get(str(height)) == local_hashes[height].hex()
            ),
            None,
        )
        if common_height is None:
            raise ProtocolError("No common block in locator response")

        for height in range(common_height + 1, remote_tip + 1):
            await send(writer, {"type": "block", "height": height})
            data = (await receive(reader)).get("block")
            block = Block.from_bytes(json.dumps(data).encode())
            if block.header.height != height:
                raise ProtocolError("Unexpected block height")
            await self.store.accept_peer_block(block)

    async def _sync_transactions(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        offset = 0
        while True:
            await send(writer, {"type": "inventory", "offset": offset})
            ids = (await receive(reader)).get("ids")
            if not isinstance(ids, list) or len(ids) > INVENTORY_PAGE_SIZE:
                raise ProtocolError("Invalid inventory")
            for tx_id in ids:
                if isinstance(tx_id, str):
                    await self._sync_transaction(reader, writer, tx_id)
            if len(ids) < INVENTORY_PAGE_SIZE:
                return
            offset += len(ids)

    async def _sync_transaction(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tx_id: str
    ) -> None:
        if len(tx_id) != 64:
            return
        try:
            status, _ = await self.store.get_transaction_status(tx_id)
        except InvalidAddressError:
            return
        if status in (
            TransactionStatus.PENDING,
            TransactionStatus.CONFIRMED,
            TransactionStatus.FINALIZED,
        ):
            return

        await send(writer, {"type": "transaction", "id": tx_id})
        response = await receive(reader)
        if "transaction" not in response:
            raise ProtocolError("Invalid transaction response")
        data = response["transaction"]
        if data is None:
            return
        tx = Transaction.from_dict(data)
        if tx.tx_id != tx_id:
            raise ProtocolError("Incorrect transaction id")
        with suppress(ValueError):
            await self.store.submit_transaction(tx)
