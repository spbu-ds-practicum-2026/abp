"""Framing and full-duplex P2P sessions negotiated at handshake."""

import asyncio
import json
import struct
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING

from core.block import Block
from core.transaction import Transaction

if TYPE_CHECKING:
    from .service import P2PService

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
    ):
        super().__init__(reader, writer)
        self.service = service
        self.outgoing = outgoing
        self._response: asyncio.Future[Message] | None = None
        self._inbox: asyncio.Queue[Message] = asyncio.Queue(64)
        self._outbox: asyncio.Queue[Block | Transaction] = asyncio.Queue(64)
        self._known: dict[str, None] = {}
        self._pong = asyncio.Event()
        self._sequence = 0
        self._sync_pending = False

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
        if self._outbox.full():
            # Never block a local commit on a slow peer. Reconnect and reconcile.
            self.writer.close()
            return
        self.seen(item)
        self._outbox.put_nowait(item)

    async def request(self, message: Message) -> Message:
        # Only the worker initiates requests. Notifications always carry a type,
        # responses never do, so a push cannot be mistaken for a reply.
        self._response = asyncio.get_running_loop().create_future()
        try:
            await send(self.writer, message)
            return await asyncio.wait_for(self._response, IO_TIMEOUT)
        finally:
            self._response = None

    async def _write(self) -> None:
        while True:
            item = await self._outbox.get()
            kind = "push_block" if isinstance(item, Block) else "push_tx"
            await send(self.writer, {"type": kind, "data": json.loads(item.to_bytes())})

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(min(self.service.interval, IO_TIMEOUT / 3))
            _, height, tip = await self.service.store.canonical_summary()
            self._sequence += 1
            self._pong.clear()
            await send(
                self.writer,
                {"type": "heartbeat", "seq": self._sequence, "height": height, "tip": tip.hex()},
            )
            await asyncio.wait_for(self._pong.wait(), IO_TIMEOUT)

    def _schedule_sync(self, height: int) -> None:
        if not self._sync_pending:
            if self._inbox.full():
                raise ProtocolError("Peer backlog exceeded")
            self._sync_pending = True
            self._inbox.put_nowait({"type": "sync", "height": height})

    async def _read(self) -> None:
        while True:
            msg = await receive(self.reader)
            kind = msg.get("type")
            if "type" not in msg:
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
                await send(self.writer, {"type": "heartbeat_ack", "seq": seq})
                self._schedule_sync(height)
            elif kind == "heartbeat_ack":
                if type(msg.get("seq")) is int and msg["seq"] == self._sequence:
                    self._pong.set()
            elif kind in ("push_tx", "push_block"):
                if self._inbox.full():
                    raise ProtocolError("Peer backlog exceeded")
                self._inbox.put_nowait(msg)
            else:
                await send(self.writer, await self.service._respond(msg))

    async def _work(self) -> None:
        while True:
            msg = await self._inbox.get()
            if msg["type"] == "sync":
                await self.service.synchronize(self, msg["height"])
                self._sync_pending = False
            elif msg["type"] == "push_tx":
                tx = Transaction.from_dict(msg.get("data"))
                self.seen(tx)
                # Conflicting spends can be valid on different branches.
                with suppress(ValueError):
                    await self.service.store.submit_transaction(tx)
            else:
                block = Block.from_bytes(json.dumps(msg.get("data")).encode())
                await self.service._accept_block(self, block)

    async def run(self, height: int) -> None:
        self._schedule_sync(height)
        unsubscribe = self.service.store.subscribe(self.broadcast)
        tasks = [
            asyncio.create_task(fn())
            for fn in (self._read, self._write, self._work, self._heartbeat)
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            unsubscribe()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
