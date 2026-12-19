import asyncio
import json
import secrets
from collections.abc import Callable, Iterable
from contextlib import suppress
from math import isfinite
from pathlib import Path
from typing import TypedDict, TypeGuard

import grpc
import structlog
from core.block import Block
from core.errors import InvalidAddressError
from core.transaction import Transaction

from node.p2p.address import MAX_PEERS, PeerAddress
from node.p2p.session import (
    INVENTORY_PAGE_SIZE,
    IO_TIMEOUT,
    MAX_FRAME,
    Link,
    Message,
    ProtocolError,
    Session,
    receive,
    send,
)
from node.store import NodeStore, TransactionStatus

log = structlog.get_logger("node.p2p")
PROTOCOL_VERSION = 1
MAX_LOCATOR_HEIGHTS = 64
MAX_BLOCKS_BATCH = 64
MAX_BATCH_RESPONSE_BYTES = MAX_FRAME // 2
MAX_SQLITE_INTEGER = (1 << 63) - 1


class HelloMessage(TypedDict):
    type: str
    version: int
    genesis: str
    height: int
    tip: str
    node_id: str
    name: str
    address: str
    batch_blocks: bool


def _is_index(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= MAX_SQLITE_INTEGER


def _valid_hex_hash(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _parse_node_id(value: object) -> str | None:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and all(c.isascii() and c.isprintable() and not c.isspace() for c in value)
    ):
        return value
    return None


def _parse_node_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 64 or not all(c.isprintable() for c in cleaned):
        return ""
    return cleaned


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
        port: int | None,
        advertise: PeerAddress | None,
        seeds: Iterable[PeerAddress] = (),
        *,
        seeds_file: str = "",
        node_id: str | None = None,
        node_name: str = "",
        interval: float = 5.0,
        mempool_interval: float = 30.0,
    ) -> None:
        self.store = store
        self.host = host
        self.port = port
        self.advertised_peer = advertise
        self.node_id = node_id or getattr(store, "node_id", None) or ""
        self.node_name = node_name.strip()
        self.interval = interval
        self.mempool_interval = mempool_interval
        self._discovered = asyncio.Event()
        self.peers = set(seeds)
        self.seeds_file = Path(seeds_file) if seeds_file else None
        self._file_seeds: set[PeerAddress] = set()
        self.server: asyncio.Server | None = None
        self._started = False
        self._sync_task: asyncio.Task[None] | None = None
        self._connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self._peer_lock = asyncio.Lock()
        self._outgoing: dict[PeerAddress, asyncio.Task[None]] = {}
        self.on_activity: Callable[[str, bool, str, str | None], None] | None = None
        self._activity_observers: set[Callable[[str, bool, str, str | None], None]] = set()
        self.sessions: dict[str, Session] = {}
        self.failures: dict[PeerAddress, str] = {}

    def subscribe_activity(self, callback: Callable[[str, bool, str, str | None], None]):
        self._activity_observers.add(callback)
        return lambda: self._activity_observers.discard(callback)

    def emit_activity(self, peer: str, outbound: bool, kind: str, ref: str | None) -> None:
        callbacks = set(self._activity_observers)
        if self.on_activity is not None:
            callbacks.add(self.on_activity)
        for callback in callbacks:
            try:
                callback(peer, outbound, kind, ref)
            except Exception:  # noqa: BLE001 - diagnostics must never disconnect a peer
                log.warning("P2P activity observer failed")

    def _default_port(self) -> int:
        if self.port:
            return self.port
        if self.server is not None and self.server.sockets:
            return self.server.sockets[0].getsockname()[1]
        return 0

    def _parse_peer_address(self, address: object) -> PeerAddress | None:
        if not isinstance(address, str) or not address.strip():
            return None
        try:
            return PeerAddress.parse(address, self._default_port())
        except ValueError:
            return None

    def _connected_addresses(self) -> set[PeerAddress]:
        return {
            session.peer_address
            for session in self.sessions.values()
            if session.peer_address is not None
        }

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("P2P service is already running")
        if not self.node_id:
            self.node_id = (
                await self.store.get_node_id()
                if hasattr(self.store, "get_node_id")
                else secrets.token_hex(8)
            )
        for peer in await self.store.get_known_peers():
            if len(self.peers) >= MAX_PEERS:
                break
            if peer != self.advertised_peer and not peer.session_only:
                self.peers.add(peer)

        if self.port is not None:
            server = await asyncio.start_server(
                self._accept, self.host, self.port, start_serving=False
            )
            self.server = server
            try:
                await server.start_serving()
            except OSError, asyncio.CancelledError:
                await self.close()
                raise
        self._started = True
        self._sync_task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if not self._started and self.server is None:
            return
        server = self.server
        if server is not None:
            server.close()

        # A peer may stop reading while a response is still buffered.
        for writer in self._connections.values():
            writer.transport.abort()

        tasks = set(self._connections).union(self._outgoing.values())
        if self._sync_task is not None:
            tasks.add(self._sync_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            await server.wait_closed()
        self._sync_task = None
        self._outgoing.clear()
        self.server = None
        self._started = False

    async def _remember(self, address: object) -> None:
        if len(self.peers) >= MAX_PEERS:
            return
        peer = self._parse_peer_address(address)
        if peer is None or peer.session_only:
            return
        async with self._peer_lock:
            if peer == self.advertised_peer or peer in self.peers or len(self.peers) >= MAX_PEERS:
                return
            await self.store.remember_peer(peer)
            self.peers.add(peer)
            self._discovered.set()

    def _announce_peer(self, peer: PeerAddress) -> None:
        if peer.session_only or self.advertised_peer is None or self.advertised_peer.session_only:
            return
        for session in self.sessions.values():
            if session.peer_address != peer and session.remote_interval is not None:
                session.announce_peer(peer)

    async def _hello(self) -> HelloMessage:
        genesis, height, tip = await self.store.canonical_summary()
        return {
            "type": "hello",
            "version": PROTOCOL_VERSION,
            "genesis": genesis.hex(),
            "height": height,
            "tip": tip.hex(),
            "node_id": self.node_id,
            "name": self.node_name,
            "address": str(self.advertised_peer) if self.advertised_peer else "",
            "batch_blocks": True,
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
        self._connections[task] = writer
        task.add_done_callback(self._connections.pop)

    async def _serve_peer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = await receive(reader)
            local = await self._hello()
            height = await self._check_peer_hello(hello, local["genesis"])
            remote_address = self._parse_peer_address(hello.get("address"))
            remote_node_id = _parse_node_id(hello.get("node_id"))
            peer_id = remote_node_id or (
                str(remote_address) if remote_address is not None else None
            )
            if hello.get("stream") is True and peer_id is not None:
                await send(
                    writer, {**local, "stream": True, "mempool_interval": self.mempool_interval}
                )
                remote_tip = hello.get("tip") if _valid_hex_hash(hello.get("tip")) else None
                dialable = (
                    None
                    if remote_address is None or remote_address.session_only
                    else remote_address
                )
                await self._session(
                    reader,
                    writer,
                    peer_id,
                    height,
                    hello.get("mempool_interval"),
                    outgoing=False,
                    peer_address=dialable,
                    peer_name=_parse_node_name(hello.get("name")),
                    has_remote_node_id=remote_node_id is not None,
                    remote_tip=remote_tip,
                    batch_blocks=hello.get("batch_blocks") is True,
                )
                return
            await send(writer, local)
            while True:
                request = await receive(reader)
                await send(writer, await self._respond(request))
        except EOFError, OSError:
            pass
        except (ValueError, grpc.aio.AioRpcError) as error:
            log.debug("Invalid peer request", error=str(error))
        except Exception:
            log.exception("Could not serve peer")
        finally:
            await _close_writer(writer)

    async def _respond(self, request: Message) -> Message:
        match request.get("type"):
            case "peers":
                if self.advertised_peer is None or self.advertised_peer.session_only:
                    # Outbound-only nodes may use local/container seed addresses.
                    return {"peers": []}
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
            case "get_blocks":
                key = request.get("hash")
                if (
                    not isinstance(key, str)
                    or len(key) != 64
                    or any(c not in "0123456789abcdef" for c in key)
                ):
                    raise ProtocolError("Invalid parent hash")
                try:
                    parent = await self.store.read_block(bytes.fromhex(key))
                except grpc.aio.AioRpcError as error:
                    if error.code() != grpc.StatusCode.NOT_FOUND:
                        raise
                    return {"block": None}
                return {"block": None if parent is None else json.loads(parent.to_bytes())}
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
            case "blocks":
                from_height = request.get("from_height")
                limit = request.get("limit")
                if (
                    not _is_index(from_height)
                    or from_height == 0
                    or not _is_index(limit)
                    or not 1 <= limit <= MAX_BLOCKS_BATCH
                ):
                    raise ProtocolError("Invalid blocks range")
                heights = list(range(from_height, from_height + limit))
                hashes = await self.store.canonical_hashes_at(heights)
                contiguous = []
                for height in heights:
                    block_hash = hashes.get(height)
                    if block_hash is None:
                        break
                    contiguous.append(block_hash)
                if not contiguous:
                    return {"blocks": []}
                semaphore = asyncio.Semaphore(16)

                async def load(digest: bytes) -> Block | None:
                    async with semaphore:
                        return await self.store.read_block(digest)

                loaded = await asyncio.gather(*(load(digest) for digest in contiguous))
                items = []
                total_bytes = 0
                for block in loaded:
                    if block is None:
                        break
                    raw = block.to_bytes()
                    if items and total_bytes + len(raw) > MAX_BATCH_RESPONSE_BYTES:
                        break
                    items.append(json.loads(raw))
                    total_bytes += len(raw)
                return {"blocks": items}
            case "inventory" | "GetMempool":
                offset = request.get("offset")
                if not _is_index(offset):
                    raise ProtocolError("Invalid inventory offset")
                ids = await self.store.pending_transaction_ids(offset, INVENTORY_PAGE_SIZE)
                if request["type"] == "GetMempool":
                    return {"type": "MempoolInv", "reply": True, "ids": ids}
                return {"ids": ids}
            case "transaction" | "GetTxs":
                tx_id = request.get("id")
                tx = await self.store.pending_transaction(tx_id) if isinstance(tx_id, str) else None
                data = None if tx is None else json.loads(tx.to_bytes())
                if request["type"] == "GetTxs":
                    return {"type": "Txs", "reply": True, "transaction": data}
                return {"transaction": data}
            case _:
                raise ProtocolError("Unknown P2P message")

    async def _refresh_seeds(self) -> None:
        if self.seeds_file is None:
            return
        try:
            content = await asyncio.to_thread(self.seeds_file.read_text, encoding="utf-8")
        except FileNotFoundError:
            content = ""
        except (OSError, UnicodeError) as error:
            log.warning("Cannot read P2P seeds", error=str(error))
            return
        seeds: set[PeerAddress] = set()
        for address in content.replace(",", "\n").splitlines():
            peer = self._parse_peer_address(address)
            if peer and peer != self.advertised_peer and not peer.session_only:
                seeds.add(peer)
            if len(seeds) >= MAX_PEERS:
                break
        for peer in self._file_seeds - seeds - self.peers:
            self.failures.pop(peer, None)
        self._file_seeds = seeds

    async def _run(self) -> None:
        while True:
            await self._refresh_seeds()
            connected = self._connected_addresses()
            for peer in self.peers | self._file_seeds:
                if peer in connected or peer in self._outgoing:
                    continue
                task = asyncio.create_task(self._sync(peer))
                self._outgoing[peer] = task
                task.add_done_callback(lambda _, p=peer: self._outgoing.pop(p, None))
            with suppress(TimeoutError):
                await asyncio.wait_for(self._discovered.wait(), self.interval)
            self._discovered.clear()

    async def _session(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer_id: str,
        height: int,
        remote_interval: object,
        *,
        outgoing: bool,
        peer_address: PeerAddress | None = None,
        peer_name: str = "",
        has_remote_node_id: bool = True,
        remote_tip: str | None = None,
        batch_blocks: bool = False,
    ) -> None:
        if peer_id == self.node_id or (
            peer_address is not None and peer_address == self.advertised_peer
        ):
            return
        if remote_interval is not None and (
            type(remote_interval) not in (float, int)
            or not 0 < remote_interval
            or not isfinite(remote_interval)
        ):
            raise ProtocolError("Invalid announcement interval")
        previous = self.sessions.get(peer_id)
        if previous:
            # Simultaneous dials must pick the same TCP connection at both ends.
            local_key = (
                self.node_id
                if has_remote_node_id
                else (str(self.advertised_peer) if self.advertised_peer else self.node_id)
            )
            prefer_outgoing = local_key < peer_id
            if previous.outgoing == outgoing or outgoing != prefer_outgoing:
                return
            previous.writer.close()
        session = Session(
            reader,
            writer,
            self,
            outgoing,
            remote_interval,
            peer_id,
            peer_address=peer_address,
            peer_name=peer_name,
            remote_height=height,
            remote_tip=remote_tip,
            supports_batch_blocks=batch_blocks,
        )
        if peer_address is not None:
            self.failures.pop(peer_address, None)
        self.sessions[peer_id] = session
        session.observe(outgoing, "connected")
        if not previous and peer_address is not None and not peer_address.session_only:
            self._announce_peer(peer_address)
        log.info(
            "P2P stream connected",
            peer=peer_id,
            name=peer_name or None,
            outgoing=outgoing,
        )
        try:
            await session.run(height)
        finally:
            if self.sessions.get(peer_id) is session:
                del self.sessions[peer_id]
                session.observe(outgoing, "disconnected")
                log.info("P2P stream disconnected", peer=peer_id, name=peer_name or None)

    async def _sync(self, peer: PeerAddress) -> None:
        stage = "tcp"
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(peer.host, peer.port), IO_TIMEOUT
            )
            try:
                stage = "handshake"
                local = await self._hello()
                await send(
                    writer,
                    {
                        **local,
                        "stream": True,
                        "mempool_interval": self.mempool_interval,
                    },
                )
                hello = await receive(reader)
                if hello.get("genesis") != local["genesis"]:
                    stage = "genesis"
                height = await self._check_peer_hello(hello, local["genesis"])
                stage = "sync"
                self.failures.pop(peer, None)
                remote_tip = hello.get("tip") if _valid_hex_hash(hello.get("tip")) else None
                batch_blocks = hello.get("batch_blocks") is True
                remote_node_id = _parse_node_id(hello.get("node_id"))
                peer_id = remote_node_id or str(peer)
                if hello.get("stream") is True:
                    await self._session(
                        reader,
                        writer,
                        peer_id,
                        height,
                        hello.get("mempool_interval"),
                        outgoing=True,
                        peer_address=peer,
                        peer_name=_parse_node_name(hello.get("name")),
                        has_remote_node_id=remote_node_id is not None,
                        remote_tip=remote_tip,
                        batch_blocks=batch_blocks,
                    )
                else:
                    link = Link(reader, writer)
                    link.remote_height = height
                    link.remote_tip = remote_tip
                    link.supports_batch_blocks = batch_blocks
                    await self.synchronize(link, height)
            finally:
                await _close_writer(writer)
        except (EOFError, OSError, ValueError, RecursionError, grpc.aio.AioRpcError) as error:
            if peer not in self._connected_addresses():
                self.failures[peer] = stage
            log.debug("Peer synchronization failed", peer=str(peer), error=str(error))
        except Exception:
            log.exception("Peer synchronization error", peer=str(peer))

    async def synchronize(self, link: Link, height: int) -> None:
        peers = (await link.request({"type": "peers"})).get("peers", [])
        if isinstance(peers, list):
            for address in peers[:MAX_PEERS]:
                await self._remember(address)
        _, local, tip = await self.store.canonical_summary()
        # A local index can outlive a shard volume. Only restore the exact
        # committed header and Merkle-bound body, never a peer-selected tip.
        if not link.initialized:
            try:
                await self.store.read_block(tip, emit_activity=False)
            except grpc.aio.AioRpcError as error:
                if error.code() != grpc.StatusCode.NOT_FOUND:
                    raise
                reply = await link.request({"type": "get_blocks", "hash": tip.hex()})
                payload = reply.get("block")
                if payload is None:
                    # A different peer may have the body. Keep this session open and retry on heartbeat.
                    log.debug("Peer does not have the missing tip", height=local, tip=tip.hex())
                    return
                restored = Block.from_bytes(json.dumps(payload).encode())
                await self.store.restore_tip(restored, tip)
        if height > local or (
            link.remote_tip
            and link.remote_tip != tip.hex()
            and not await self.store.has_block(bytes.fromhex(link.remote_tip))
        ):
            await self._sync_blocks(link, min(local, height), height)
        if not link.remote_interval or not link.initialized:
            await self._sync_transactions(link)
            link.initialized = True

    async def _accept_block(self, link: Link, block: Block) -> None:
        link.seen(block)
        if await self.store.has_block(block.block_hash):
            return
        # If a pushed block is far ahead of our tip, batch-sync instead of walking one parent per RTT.
        if not await self.store.has_block(bytes.fromhex(block.header.prev_hash)):
            _, local_height, _ = await self.store.canonical_summary()
            if block.header.height - local_height > MAX_BLOCKS_BATCH:
                await self._sync_blocks(link, local_height, block.header.height)
                if await self.store.has_block(block.block_hash):
                    return
        # Resolve the exact branch, even if its parent is not canonical at the sender.
        pending = [block]
        size = len(block.to_bytes())
        while not await self.store.has_block(bytes.fromhex(block.header.prev_hash)):
            if block.header.height <= 1 or len(pending) >= 64:
                raise ProtocolError("Missing or too distant ancestor")
            key = block.header.prev_hash
            log.info("Requesting missing parent", parent=key, child=block.block_hash.hex())
            reply = await link.request({"type": "get_blocks", "hash": key})
            payload = json.dumps(reply.get("block")).encode()
            size += len(payload)
            if size > 2 * MAX_FRAME:
                raise ProtocolError("Ancestor backlog exceeded")
            parent = Block.from_bytes(payload)
            if parent.block_hash.hex() != key or parent.header.height + 1 != block.header.height:
                raise ProtocolError("Wrong ancestor")
            link.seen(parent)
            pending.append(parent)
            block = parent
        for candidate in reversed(pending):
            await self.store.accept_peer_block(candidate)

    async def _sync_blocks(self, link: Link, tip: int, remote_tip: int) -> None:
        # Sample heights at exponentially increasing distances and always include genesis.
        samples = min(MAX_LOCATOR_HEIGHTS - 1, tip.bit_length())
        heights = [tip + 1 - (1 << bit) for bit in range(samples)] + [0]
        local_hashes = await self.store.canonical_hashes_at(heights)
        remote_hashes = (await link.request({"type": "hashes", "heights": heights})).get("hashes")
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

        if getattr(link, "supports_batch_blocks", False):
            height = common_height + 1
            while height <= remote_tip:
                _, current_local, current_tip = await self.store.canonical_summary()
                if (
                    current_local >= remote_tip
                    and link.remote_tip is not None
                    and current_tip.hex() == link.remote_tip
                ):
                    return
                limit = min(MAX_BLOCKS_BATCH, remote_tip - height + 1)
                reply = await link.request(
                    {"type": "blocks", "from_height": height, "limit": limit}
                )
                batch = reply.get("blocks")
                if not isinstance(batch, list) or len(batch) > limit:
                    raise ProtocolError("Invalid blocks response")
                if not batch:
                    return
                parsed: list[Block] = []
                for data in batch:
                    block = Block.from_bytes(json.dumps(data).encode())
                    if block.header.height != height:
                        raise ProtocolError("Unexpected block height")
                    link.seen(block)
                    parsed.append(block)
                    height += 1
                if not await self.store.accept_peer_batch(parsed):
                    for block in parsed:
                        await self._accept_block(link, block)
            return

        for height in range(common_height + 1, remote_tip + 1):
            _, current_local, current_tip = await self.store.canonical_summary()
            if (
                current_local >= remote_tip
                and link.remote_tip is not None
                and current_tip.hex() == link.remote_tip
            ):
                return
            data = (await link.request({"type": "block", "height": height})).get("block")
            block = Block.from_bytes(json.dumps(data).encode())
            if block.header.height != height:
                raise ProtocolError("Unexpected block height")
            await self._accept_block(link, block)

    async def _sync_transactions(self, link: Link) -> None:
        offset = 0
        while True:
            kind = "GetMempool" if link.remote_interval else "inventory"
            page = await link.request({"type": kind, "offset": offset})
            if link.remote_interval and page.get("type") != "MempoolInv":
                raise ProtocolError("Invalid inventory reply")
            ids = page.get("ids")
            if not isinstance(ids, list) or len(ids) > INVENTORY_PAGE_SIZE:
                raise ProtocolError("Invalid inventory")
            await self.consume_inventory(link, ids)
            if len(ids) < INVENTORY_PAGE_SIZE:
                return
            offset += len(ids)

    async def consume_inventory(self, link: Link, ids: list[object]) -> None:
        for tx_id in ids:
            if not isinstance(tx_id, str) or len(tx_id) != 64:
                raise ProtocolError("Invalid transaction id")
            await self._fetch_transaction(link, tx_id)

    async def _sync_transaction(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tx_id: str
    ) -> None:
        await self._fetch_transaction(Link(reader, writer), tx_id)

    async def _fetch_transaction(self, link: Link, tx_id: str) -> None:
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

        kind = "GetTxs" if link.remote_interval else "transaction"
        response = await link.request({"type": kind, "id": tx_id})
        if link.remote_interval and response.get("type") != "Txs":
            raise ProtocolError("Invalid transaction reply")
        if link.remote_interval:
            log.debug("Txs", tx_id=tx_id, found=response.get("transaction") is not None)
        if "transaction" not in response:
            raise ProtocolError("Invalid transaction response")
        data = response["transaction"]
        if data is None:
            return
        tx = Transaction.from_dict(data)
        if tx.tx_id != tx_id:
            raise ProtocolError("Incorrect transaction id")
        link.seen(tx)
        with suppress(ValueError):
            await self.store.submit_transaction(tx)
