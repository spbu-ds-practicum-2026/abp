import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from core.block import Block, calculate_merkle_root
from core.miner import Miner
from core.transaction import Transaction, TxOutput
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dature.errors import DatureConfigError
from dishka import make_async_container
from node.config import NodeConfig, load_config
from node.di import NodeProvider
from node.p2p.address import MAX_PEERS, PeerAddress
from node.p2p.service import P2PService, receive, send
from node.store import NodeStore
from shard.service import shard_server


class P2PTest(unittest.IsolatedAsyncioTestCase):
    def test_dature_normalizes_p2p_addresses(self):
        with patch.dict(
            os.environ,
            {
                "P2P_PORT": "7000",
                "P2P_ADVERTISE": "NODE.example.com",
                "P2P_SEEDS": "node.example.com:7000, bootstrap, [2001:0DB8::1]:7200, bootstrap:7000",
                "P2P_INTERVAL": "0.5",
            },
            clear=True,
        ):
            config = load_config()
        self.assertEqual(config.advertised_peer, PeerAddress("node.example.com", 7000))
        self.assertEqual(
            config.seed_peers, {PeerAddress("bootstrap", 7000), PeerAddress("2001:db8::1", 7200)}
        )
        self.assertEqual(str(PeerAddress.parse("[2001:db8::1]", 7000)), "[2001:db8::1]:7000")
        self.assertEqual(PeerAddress.parse("::1", 7000), PeerAddress("::1", 7000))
        self.assertEqual(config.p2p_interval, 0.5)

    def test_dature_rejects_invalid_settings(self):
        env = {"P2P_PORT": "6001", "P2P_ADVERTISE": "node"}
        for key, value in (
            ("HTTP_PORT", "-1"),
            ("GRPC_PORT", "65536"),
            ("MINING_PORT", "-1"),
            ("LOCAL_SHARD_PORT", "-1"),
            ("P2P_PORT", "65536"),
            ("P2P_ADVERTISE", ""),
            ("P2P_ADVERTISE", ":6001"),
            ("P2P_ADVERTISE", "node:0"),
            ("P2P_ADVERTISE", "[invalid-ipv6]"),
            ("P2P_SEEDS", "node:abc"),
            ("P2P_SEEDS", "node:65536"),
            ("P2P_SEEDS", "bad address"),
            ("P2P_SEEDS", ",".join(f"peer-{i}" for i in range(MAX_PEERS + 1))),
            ("P2P_INTERVAL", "0"),
            ("P2P_INTERVAL", "inf"),
            ("GENESIS_DIFFICULTY_BITS", "257"),
            ("ALLOCATION_FILE", " "),
            ("LOG__LEVEL", "invalid"),
        ):
            with (
                self.subTest(key=key, value=value),
                patch.dict(os.environ, env | {key: value}, clear=True),
                self.assertRaises(DatureConfigError),
            ):
                load_config()

    def test_p2p_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            config = load_config()
        self.assertEqual(config.p2p_port, 0)
        self.assertIsNone(config.advertised_peer)

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw()
        genesis = self.root / "genesis.json"
        genesis.write_text(json.dumps({hashlib.sha256(self.public).hexdigest(): 100}))
        self.genesis = str(genesis)

    async def node(self, name, genesis=None):
        shard = f"unix:{self.root / (name + '.sock')}"
        allocation = self.root / (name + ".json")
        allocation.write_text(
            json.dumps({"range_size": 4, "segment_size": 2, "shard_endpoints": [shard]})
        )
        await self.enterAsyncContext(shard_server(self.root / (name + "-shard.db"), shard))
        cfg = NodeConfig(
            database_path=str(self.root / (name + ".db")),
            allocation_file=str(allocation),
            local_shard_port=0,
            genesis_file=genesis or self.genesis,
            genesis_difficulty_bits=0,
        )
        container = await self.enterAsyncContext(make_async_container(NodeProvider(cfg)))
        store = await container.get(NodeStore)
        peer = P2PService(store, "127.0.0.1", 0, None, interval=0.05)
        await peer.start()
        self.addAsyncCleanup(peer.close)
        peer.advertised_peer = PeerAddress("127.0.0.1", peer.server.sockets[0].getsockname()[1])
        return store, peer

    async def until(self, condition):
        async with asyncio.timeout(8):
            while not await condition():
                await asyncio.sleep(0.05)

    async def test_propagates_transactions_and_blocks(self):
        a, pa = await self.node("a")
        b, pb = await self.node("b")
        c, pc = await self.node("c")
        pb.peers.add(pa.advertised_peer)
        pc.peers.add(pb.advertised_peer)
        unsigned = await a.prepare_transaction(self.public, "ab" * 32, 20)
        signature = self.key.sign(unsigned.signing_bytes())
        tx = replace(
            unsigned, inputs=tuple(replace(i, signature=signature) for i in unsigned.inputs)
        )
        await a.submit_transaction(tx)

        async def tx_arrived():
            return any(t.tx_id == tx.tx_id for t in await c.pending_transactions())

        await self.until(tx_arrived)
        block = Miner().build_next_block(await c.get_tip_block(), (tx,), "cd" * 32)
        self.assertTrue(await c.submit_mined_block(block))

        async def block_arrived():
            return (await a.get_tip_header()).block_hash == block.block_hash

        await self.until(block_arrived)

        async def balance_arrived():
            return (await b.get_balance(bytes.fromhex("ab" * 32)))[0] == 20

        await self.until(balance_arrived)

    async def test_discovered_peers_survive_service_restart(self):
        store, peer = await self.node("persistent")
        discovered = PeerAddress("127.0.0.1", 9)
        await peer._remember(str(discovered))
        await peer.close()

        restarted = P2PService(store, "127.0.0.1", 0, None, interval=0.05)
        await restarted.start()
        self.addAsyncCleanup(restarted.close)

        self.assertIn(discovered, restarted.peers)
        self.assertIn(discovered, await store.get_known_peers())

    async def test_concurrent_discovery_respects_peer_limit(self):
        store, peer = await self.node("limited")
        await peer.close()
        await asyncio.gather(*(peer._remember(f"peer-{i}:6001") for i in range(MAX_PEERS + 3)))
        self.assertEqual(len(peer.peers), MAX_PEERS)
        self.assertEqual(set(await store.get_known_peers()), peer.peers)

    async def test_shutdown_closes_a_peer_waiting_to_handshake(self):
        _, peer = await self.node("shutdown")
        reader, writer = await asyncio.open_connection(
            peer.advertised_peer.host, peer.advertised_peer.port
        )
        try:
            async with asyncio.timeout(2):
                await peer.close()
                self.assertEqual(await reader.read(), b"")
                await peer.close()
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_inventory_and_lookup_include_transactions_beyond_the_mining_limit(self):
        _, peer = await self.node("inventory")
        transactions = [
            Transaction((), (TxOutput("aa" * 32, amount),)) for amount in range(1, 1026)
        ]
        with closing(sqlite3.connect(self.root / "inventory.db", autocommit=True)) as db:
            db.executemany(
                "INSERT INTO mempool (tx_id, [transaction]) VALUES (?, ?)",
                [(tx.tx_id, tx.to_bytes().decode()) for tx in transactions],
            )
        reader, writer = await asyncio.open_connection(
            peer.advertised_peer.host, peer.advertised_peer.port
        )
        try:
            await send(writer, await peer._hello())
            await receive(reader)
            await send(writer, {"type": "inventory", "offset": 1024})
            last = transactions[-1]
            self.assertEqual(await receive(reader), {"ids": [last.tx_id]})
            await send(writer, {"type": "transaction", "id": last.tx_id})
            self.assertEqual(await receive(reader), {"transaction": json.loads(last.to_bytes())})
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_rejects_other_genesis(self):
        a, pa = await self.node("a")
        other = self.root / "other.json"
        other.write_text("{}")
        b, pb = await self.node("b", str(other))
        pb.peers.add(pa.advertised_peer)
        block = Miner().build_next_block(await a.get_tip_block(), (), "cd" * 32)
        await a.submit_mined_block(block)
        await asyncio.sleep(0.3)
        self.assertEqual((await b.get_tip_header()).height, 0)
        self.assertNotIn(pb.advertised_peer, pa.peers)

    async def test_partition_reorganizes_to_longer_branch(self):
        a, pa = await self.node("a")
        b, pb = await self.node("b")
        a_block = Miner().build_next_block(await a.get_tip_block(), (), "aa" * 32)
        b_block = Miner().build_next_block(await b.get_tip_block(), (), "bb" * 32)
        await a.submit_mined_block(a_block)
        await b.submit_mined_block(b_block)
        b_next = Miner().build_next_block(b_block, (), "bb" * 32)
        await b.submit_mined_block(b_next)
        pb.peers.add(pa.advertised_peer)

        async def converged():
            return (await a.get_tip_header()).block_hash == b_next.block_hash

        await self.until(converged)
        self.assertEqual((await a.get_balance(bytes.fromhex("aa" * 32)))[0], 0)
        self.assertEqual((await a.get_balance(bytes.fromhex("bb" * 32)))[0], 100)

    async def test_invalid_peer_block_is_not_stored(self):
        store, _ = await self.node("a")
        block = Miner().build_next_block(await store.get_tip_block(), (), "aa" * 32)
        transactions = (Transaction((), (TxOutput("aa" * 32, 51),), coinbase_height=1),)
        block = Block(
            replace(block.header, tx_root=calculate_merkle_root(transactions)), transactions
        )
        with self.assertRaises(ValueError):
            await store.accept_peer_block(block)
        self.assertIsNone(await store.read_block(block.block_hash))

    async def connect_stream(self, pa, pb):
        pb.peers.add(pa.advertised_peer)

        async def synced():
            return all(
                other.advertised_peer in peer.sessions
                and not peer.sessions[other.advertised_peer]._sync_pending
                for peer, other in ((pa, pb), (pb, pa))
            )

        await self.until(synced)
        return pa.sessions[pb.advertised_peer]

    @staticmethod
    def without_discovery(respond):
        async def filtered(request):
            if request["type"] == "peers":
                return {"peers": []}
            return await respond(request)

        return filtered

    async def test_broadcast_without_polling_and_no_echo(self):
        a, pa = await self.node("sender")
        b, pb = await self.node("relay")
        c, pc = await self.node("receiver")
        # No automatic discovery of a shortcut from A to C.
        with patch.object(pb, "_respond", side_effect=self.without_discovery(pb._respond)):
            await self.connect_stream(pa, pb)
            await self.connect_stream(pb, pc)

        events = []
        for name, store in (("a", a), ("b", b), ("c", c)):
            self.addCleanup(store.subscribe(lambda item, n=name: events.append((n, item))))
        with (
            patch.object(pa, "synchronize"),
            patch.object(pb, "synchronize"),
            patch.object(pc, "synchronize"),
        ):
            unsigned = await a.prepare_transaction(self.public, "ab" * 32, 20)
            tx = replace(
                unsigned,
                inputs=tuple(
                    replace(i, signature=self.key.sign(unsigned.signing_bytes()))
                    for i in unsigned.inputs
                ),
            )
            await a.submit_transaction(tx)
            await a.submit_transaction(tx)
            await self.until(lambda: c.pending_transaction(tx.tx_id))
            self.assertEqual([n for n, t in events if t == tx], ["a", "b", "c"])
            block = Miner().build_next_block(await c.get_tip_block(), (tx,), "cd" * 32)
            self.assertTrue(await c.submit_mined_block(block))

            async def arrived():
                return (await a.get_tip_header()).block_hash == block.block_hash

            await self.until(arrived)
            self.assertEqual([n for n, t in events if isinstance(t, Block)], ["c", "b", "a"])
            self.assertEqual((await b.get_balance(bytes.fromhex("ab" * 32)))[0], 20)

    async def test_heartbeat_catches_missed_push_without_reconnecting(self):
        a, pa = await self.node("sender")
        b, pb = await self.node("receiver")
        session = await self.connect_stream(pa, pb)
        block = Miner().build_next_block(await a.get_tip_block(), (), "aa" * 32)
        with patch.object(a, "_publish"):
            await a.submit_mined_block(block)

        async def arrived():
            return (await b.get_tip_header()).block_hash == block.block_hash

        await self.until(arrived)
        self.assertIs(pa.sessions[pb.advertised_peer], session)
        session.writer.close()

        async def reconnected():
            current = pa.sessions.get(pb.advertised_peer)
            return current and current is not session

        await self.until(reconnected)

    async def test_child_push_requests_exact_parent_before_commit(self):
        a, pa = await self.node("sender")
        b, pb = await self.node("receiver")
        await self.connect_stream(pa, pb)
        first = Miner().build_next_block(await a.get_tip_block(), (), "aa" * 32)
        second = Miner().build_next_block(first, (), "aa" * 32)
        requested = asyncio.Event()
        release = asyncio.Event()
        original = pa._respond

        async def respond(request):
            if request["type"] == "get_blocks":
                self.assertEqual(request["hash"], first.block_hash.hex())
                requested.set()
                await release.wait()
            return await original(request)

        with patch.object(pb, "synchronize"), patch.object(pa, "_respond", side_effect=respond):
            with patch.object(a, "_publish"):
                await a.submit_mined_block(first)
            await a.submit_mined_block(second)
            await asyncio.wait_for(requested.wait(), 3)
            self.assertEqual((await b.get_tip_header()).height, 0)
            self.assertFalse(await b.has_block(second.block_hash))
            release.set()

            async def arrived():
                return (await b.get_tip_header()).block_hash == second.block_hash

            await self.until(arrived)
            self.assertEqual((await b.get_balance(bytes.fromhex("aa" * 32)))[0], 100)

    async def test_heartbeat_timeout_even_when_other_messages_arrive(self):
        _, pa = await self.node("a")
        _, pb = await self.node("b")
        session = await self.connect_stream(pa, pb)
        opposite = pb.sessions[pa.advertised_peer]
        dropped = asyncio.Event()

        async def skip_ack(writer, message):
            if writer is opposite.writer and message.get("type") == "heartbeat_ack":
                dropped.set()
                return
            await send(writer, message)

        async def changed():
            return pa.sessions.get(pb.advertised_peer) is not session

        with (
            patch("node.p2p.session.IO_TIMEOUT", 0.5),
            patch("node.p2p.session.send", side_effect=skip_ack),
        ):
            await asyncio.wait_for(dropped.wait(), 2)
            await self.until(changed)
        await self.connect_stream(pa, pb)
        self.assertIsNot(session, pa.sessions[pb.advertised_peer])

    async def test_wrong_parent_does_not_publish_child(self):
        a, pa = await self.node("parent")
        b, pb = await self.node("child")
        session = await self.connect_stream(pa, pb)
        tip = await a.get_tip_block()
        first = Miner().build_next_block(tip, (), "aa" * 32)
        second = Miner().build_next_block(first, (), "aa" * 32)
        wrong = Miner().build_next_block(tip, (), "bb" * 32)
        requested = asyncio.Event()
        original = pa._respond

        async def respond(request):
            if request["type"] == "get_blocks":
                requested.set()
                return {"block": json.loads(wrong.to_bytes())}
            return await original(request)

        with patch.object(pa, "_respond", side_effect=respond):
            session.broadcast(second)
            await asyncio.wait_for(requested.wait(), 3)

            async def disconnected():
                return pa.sessions.get(pb.advertised_peer) is not session

            await self.until(disconnected)
        self.assertEqual((await b.get_tip_header()).height, 0)
        self.assertFalse(await b.has_block(second.block_hash))
        self.assertFalse(await b.has_block(wrong.block_hash))
