"""Framing and full-duplex P2P sessions negotiated at handshake."""

import asyncio
import json
import struct
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING

import structlog
from core.block import Block
from core.transaction import Transaction

if TYPE_CHECKING:
    from .address import PeerAddress
    from .service import P2PService

log = structlog.get_logger("node.p2p")
INVENTORY_PAGE_SIZE = 1024
MAX_FRAME = 8 * 1024 * 1024
IO_TIMEOUT = 10
FRAME_HEADER = struct.Struct("!I")

type Message = dict[str, object]


class ProtocolError(ValueError):
    pass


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


class Link:
    """Version 1 exchange with peers that only implement polling."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer
        self.remote_interval: float | None = None
        self.remote_height: int | None = None
        self.remote_tip: str | None = None
        self.supports_batch_blocks = False
        self.initialized = False

    async def request(self, message: Message) -> Message:
        await send(self.writer, message)
        return await receive(self.reader)

    def seen(self, item: Block | Transaction) -> None:
        pass


class Session(Link):
    """One reader, one sequential sync worker, independent push and heartbeat writers."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        service: P2PService,
        outgoing: bool,
        remote_interval: float | None,
        peer_id: str,
        *,
        peer_address: PeerAddress | None = None,
        peer_name: str = "",
        remote_height: int | None = None,
        remote_tip: str | None = None,
        supports_batch_blocks: bool = False,
    ):
        super().__init__(reader, writer)
        self.service = service
        self.peer = peer_id
        self.peer_id = peer_id
        self.peer_address = peer_address
        self.peer_name = peer_name
        self.remote_interval = remote_interval
        self._pull_pending = False
        self._last_inventory = asyncio.get_running_loop().time()
        self.outgoing = outgoing
        self.remote_height = remote_height
        self.remote_tip = remote_tip
        self.supports_batch_blocks = supports_batch_blocks
        self._response: asyncio.Future[Message] | None = None
        self._inbox: asyncio.Queue[Message] = asyncio.Queue(256)
        self._outbox: asyncio.Queue[Block | Transaction | Message] = asyncio.Queue(256)
        self._write_lock = asyncio.Lock()
        self._known: dict[str, None] = {}
        self._pong = asyncio.Event()
        self._sequence = 0
        self._sync_pending = False
        self._pending_sync_height: int | None = None
        self._last_synced_tip: str | None = None

    def observe(self, outbound: bool, kind: object, ref: str | None = None) -> None:
        # No peer-controlled payloads, signatures or arbitrary labels in telemetry.
        if kind not in (
            "heartbeat",
            "heartbeat_ack",
            "NewPeer",
            "MempoolInv",
            "GetMempool",
            "GetTxs",
            "Txs",
            "push_tx",
            "push_block",
            "peers",
            "hashes",
            "block",
            "blocks",
            "get_blocks",
            "transaction",
            "inventory",
            "connected",
            "disconnected",
        ):
            kind = "reply" if kind is None else "unknown"
        self.service.emit_activity(self.peer, outbound, str(kind), ref)

    async def _send(self, message: Message, ref: str | None = None) -> None:
        async with self._write_lock:
            await send(self.writer, message)
        self.observe(True, message.get("type"), ref)

    @staticmethod
    def _key(item: Block | Transaction) -> str:
        return item.block_hash.hex() if isinstance(item, Block) else item.tx_id

    def seen(self, item: Block | Transaction) -> None:
        self._known[self._key(item)] = None
        if len(self._known) > 4096:
            del self._known[next(iter(self._known))]

    def broadcast(self, item: Block | Transaction) -> None:
        if self._key(item) in self._known:
            return
        if (
            isinstance(item, Block)
            and self.remote_height is not None
            and item.header.height < self.remote_height
        ):
            return
        if self._outbox.full():
            # Never block a local commit or drop a healthy link during catch-up bursts.
            return
        self.seen(item)
        self._outbox.put_nowait(item)

    def announce_peer(self, peer: PeerAddress) -> None:
        # Periodic peer discovery covers a dropped hint on a congested link.
        if not self._outbox.full():
            self._outbox.put_nowait({"type": "NewPeer", "address": str(peer)})

    def request_mempool(self) -> None:
        # Serialize pulls with all other requests on this link.
        if self.initialized and not self._pull_pending and not self._inbox.full():
            self._pull_pending = True
            self._inbox.put_nowait({"type": "pull"})

    async def _announce(self) -> None:
        while True:
            await asyncio.sleep(self.service.mempool_interval)
            offset = 0
            while True:
                ids = await self.service.store.pending_transaction_ids(offset, INVENTORY_PAGE_SIZE)
                await self._send({"type": "MempoolInv", "ids": ids})
                log.debug("MempoolInv", peer=self.writer.get_extra_info("peername"), ids=ids)
                if len(ids) < INVENTORY_PAGE_SIZE:
                    break
                offset += len(ids)

    async def _watch_inventory(self) -> None:
        assert self.remote_interval is not None
        clock = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(
                max(0, self._last_inventory + 2 * self.remote_interval - clock.time())
            )
            if clock.time() - self._last_inventory >= 2 * self.remote_interval:
                self.request_mempool()
                self._last_inventory = clock.time()

    async def request(self, message: Message) -> Message:
        # One outstanding request. Typed replies are marked to disambiguate pushes.
        if message["type"] in ("GetMempool", "GetTxs"):
            log.debug(
                "Requesting mempool data", peer=self.writer.get_extra_info("peername"), **message
            )
        self._response = asyncio.get_running_loop().create_future()
        try:
            await self._send(message)
            return await asyncio.wait_for(self._response, IO_TIMEOUT)
        finally:
            self._response = None

    async def _write(self) -> None:
        while True:
            item = await self._outbox.get()
            if isinstance(item, dict):
                await self._send(item)
                continue
            kind = "push_block" if isinstance(item, Block) else "push_tx"
            await self._send({"type": kind, "data": json.loads(item.to_bytes())}, self._key(item))

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(min(self.service.interval, IO_TIMEOUT / 3))
            _, height, tip = await self.service.store.canonical_summary()
            self._sequence += 1
            self._pong.clear()
            await self._send(
                {"type": "heartbeat", "seq": self._sequence, "height": height, "tip": tip.hex()},
            )
            await asyncio.wait_for(self._pong.wait(), IO_TIMEOUT)

    def _schedule_sync(self, height: int) -> None:
        if self._sync_pending:
            self._pending_sync_height = max(self._pending_sync_height or 0, height)
            return
        if self._inbox.full():
            raise ProtocolError("Peer backlog exceeded")
        self._sync_pending = True
        self._inbox.put_nowait({"type": "sync", "height": height})

    async def _read(self) -> None:
        while True:
            msg = await receive(self.reader)
            kind = msg.get("type")
            if kind not in ("push_tx", "push_block"):
                self.observe(
                    False, kind if kind not in ("connected", "disconnected") else "unknown"
                )
            if "type" not in msg or msg.get("reply") is True:
                if self._response is None or self._response.done():
                    raise ProtocolError("Unexpected reply")
                self._response.set_result(msg)
            elif kind == "heartbeat":
                height = msg.get("height")
                if type(height) is not int or not 0 <= height < 2**63:
                    raise ProtocolError("Invalid heartbeat height")
                seq = msg.get("seq")
                if type(seq) is not int or seq < 1:
                    raise ProtocolError("Invalid heartbeat sequence")
                tip = msg.get("tip")
                if (
                    not isinstance(tip, str)
                    or len(tip) != 64
                    or any(c not in "0123456789abcdef" for c in tip)
                ):
                    raise ProtocolError("Invalid heartbeat tip")
                self.remote_height, self.remote_tip = height, tip
                await self._send({"type": "heartbeat_ack", "seq": seq})
                if (
                    not self.initialized
                    or self.remote_interval is None
                    or tip != self._last_synced_tip
                ):
                    self._schedule_sync(height)
            elif kind == "heartbeat_ack":
                if type(msg.get("seq")) is int and msg["seq"] == self._sequence:
                    self._pong.set()
            elif kind == "NewPeer" and self.remote_interval:
                await self.service._remember(msg.get("address"))
            elif kind in ("push_tx", "push_block", "MempoolInv"):
                if kind == "MempoolInv":
                    ids = msg.get("ids")
                    if (
                        not self.remote_interval
                        or not isinstance(ids, list)
                        or len(ids) > INVENTORY_PAGE_SIZE
                    ):
                        raise ProtocolError("Invalid announcement")
                    self._last_inventory = asyncio.get_running_loop().time()
                if self._inbox.full():
                    raise ProtocolError("Peer backlog exceeded")
                self._inbox.put_nowait(msg)
            else:
                await self._send(await self.service._respond(msg))

    async def _work(self) -> None:
        while True:
            msg = await self._inbox.get()
            if msg["type"] == "sync":
                target = max(msg["height"], self.remote_height or 0)
                while True:
                    self._pending_sync_height = None
                    synced_tip = self.remote_tip
                    await self.service.synchronize(self, target)
                    _, local_height, local_tip = await self.service.store.canonical_summary()
                    if synced_tip is not None and (
                        local_tip.hex() == synced_tip or local_height >= target
                    ):
                        self._last_synced_tip = synced_tip
                    next_target = self._pending_sync_height
                    if next_target is None or next_target <= target:
                        break
                    target = next_target
                self._sync_pending = False
            elif msg["type"] == "pull":
                await self.service._sync_transactions(self)
                self._pull_pending = False
            elif msg["type"] == "MempoolInv":
                await self.service.consume_inventory(self, msg["ids"])
            elif msg["type"] == "push_tx":
                tx = Transaction.from_dict(msg.get("data"))
                self.observe(False, "push_tx", tx.tx_id)
                self.seen(tx)
                # Conflicting spends can be valid on different branches.
                with suppress(ValueError):
                    await self.service.store.submit_transaction(tx)
            else:
                block = Block.from_bytes(json.dumps(msg.get("data")).encode())
                self.observe(False, "push_block", block.block_hash.hex())
                await self.service._accept_block(self, block)

    async def run(self, height: int) -> None:
        self._schedule_sync(height)
        unsubscribe = self.service.store.subscribe(self.broadcast)
        tasks = [
            asyncio.create_task(fn())
            for fn in (self._read, self._write, self._work, self._heartbeat)
        ]
        if self.remote_interval:
            tasks.extend(
                asyncio.create_task(fn()) for fn in (self._announce, self._watch_inventory)
            )
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            unsubscribe()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
