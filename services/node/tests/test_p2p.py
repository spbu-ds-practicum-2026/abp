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
from grpclib import GRPCError
from grpclib.const import Status
from node.config import NodeConfig, load_config
from node.di import NodeProvider
from node.grpc.generated.pmwallet.mining.v1 import GetBlockTemplateRequest
from node.grpc.mining_service import MiningService
from node.p2p.address import MAX_PEERS, PeerAddress
from node.p2p.service import P2PService, receive, send
from node.storage.mempool import Mempool
from node.store import NodeStore
from shard.service import shard_server


class P2PTest(unittest.IsolatedAsyncioTestCase):
    def test_dature_normalizes_p2p_addresses(self):
        with patch.dict(
            os.environ,
            {
                "NODE_NAME": "  seed-1  ",
                "P2P_PORT": "7000",
                "P2P_ADVERTISE": "NODE.example.com",
                "P2P_SEEDS": "node.example.com:7000, bootstrap, [2001:0DB8::1]:7200, bootstrap:7000",
                "P2P_INTERVAL": "0.5",
                "P2P_MEMPOOL_INTERVAL": "12",
            },
            clear=True,
        ):
            config = load_config()
        self.assertEqual(config.node_name, "seed-1")
        self.assertTrue(config.p2p_enabled)
        self.assertEqual(config.advertised_peer, PeerAddress("node.example.com", 7000))
        self.assertEqual(
            config.seed_peers, {PeerAddress("bootstrap", 7000), PeerAddress("2001:db8::1", 7200)}
        )
        self.assertEqual(str(PeerAddress.parse("[2001:db8::1]", 7000)), "[2001:db8::1]:7000")
        self.assertEqual(PeerAddress.parse("::1", 7000), PeerAddress("::1", 7000))
        self.assertEqual(config.p2p_interval, 0.5)
        self.assertEqual(config.p2p_mempool_interval, 12)

    def test_p2p_advertise_is_optional_and_seeds_enable_outbound_p2p(self):
        with patch.dict(os.environ, {"P2P_PORT": "6001"}, clear=True):
            listening = load_config()
        self.assertTrue(listening.p2p_enabled)
        self.assertEqual(listening.p2p_port, 6001)
        self.assertIsNone(listening.advertised_peer)

        with patch.dict(os.environ, {"P2P_SEEDS": "seed.example.com:6001"}, clear=True):
            outbound = load_config()
        self.assertTrue(outbound.p2p_enabled)
        self.assertEqual(outbound.p2p_port, 0)
        self.assertIsNone(outbound.advertised_peer)
        self.assertEqual(outbound.seed_peers, {PeerAddress("seed.example.com", 6001)})

        with (
            patch.dict(os.environ, {"P2P_ADVERTISE": "node.example.com:6001"}, clear=True),
            self.assertRaises(DatureConfigError),
        ):
            load_config()

        with (
            patch.dict(os.environ, {"P2P_SEEDS": "seed.example.com"}, clear=True),
            self.assertRaises(DatureConfigError),
        ):
            load_config()

    def test_dature_rejects_invalid_settings(self):
        env = {"P2P_PORT": "6001", "P2P_ADVERTISE": "node"}
        for key, value in (
            ("HTTP_PORT", "-1"),
            ("GRPC_PORT", "65536"),
            ("MINING_PORT", "-1"),
            ("LOCAL_SHARD_PORT", "-1"),
            ("P2P_PORT", "65536"),
            ("P2P_ADVERTISE", ":6001"),
            ("P2P_ADVERTISE", "node:0"),
            ("P2P_ADVERTISE", "[invalid-ipv6]"),
            ("P2P_SEEDS", "node:abc"),
            ("P2P_SEEDS", "node:65536"),
            ("P2P_SEEDS", "bad address"),
            ("P2P_SEEDS", ",".join(f"peer-{i}" for i in range(MAX_PEERS + 1))),
            ("P2P_INTERVAL", "0"),
            ("P2P_INTERVAL", "inf"),
            ("P2P_MEMPOOL_INTERVAL", "0"),
            ("P2P_MEMPOOL_INTERVAL", "nan"),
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

    def test_default_watches_seed_file_without_listening(self):
        with patch.dict(os.environ, {}, clear=True):
            config = load_config()
        self.assertTrue(config.p2p_enabled)
        self.assertEqual(config.p2p_port, 0)
        self.assertEqual(config.p2p_seeds_file, "p2p-seeds.txt")

    def test_p2p_can_be_disabled(self):
        with patch.dict(os.environ, {"P2P_SEEDS_FILE": ""}, clear=True):
            config = load_config()
        self.assertFalse(config.p2p_enabled)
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

    async def node(self, name, genesis=None, *, outbound_only=False, node_name="", bits=0):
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
            genesis_difficulty_bits=bits,
            node_name=node_name,
        )
        container = await self.enterAsyncContext(make_async_container(NodeProvider(cfg)))
        store = await container.get(NodeStore)
        peer = P2PService(
            store,
            "127.0.0.1",
            None if outbound_only else 0,
            None,
            node_id=store.node_id,
            node_name=cfg.node_name,
            interval=0.05,
        )
        await peer.start()
        self.addAsyncCleanup(peer.close)
        if not outbound_only:
            peer.advertised_peer = PeerAddress("127.0.0.1", peer.server.sockets[0].getsockname()[1])
        return store, peer

    async def until(self, condition):
        async with asyncio.timeout(8):
            while not await condition():
                await asyncio.sleep(0.05)

    async def test_late_seed_file_and_unavailable_bootstrap(self):
        source, bootstrap = await self.node("late")
        address = bootstrap.advertised_peer
        await bootstrap.close()
        store, peer = await self.node("isolated", outbound_only=True)
        peer.seeds_file = self.root / "peers.txt"
        block = Miner().build_next_block(await store.get_tip_block(), (), "cd" * 32)
        self.assertTrue(await store.submit_mined_block(block))
        peer.seeds_file.write_text(f"bad address, {address}")

        async def offline():
            return address in peer.failures

        await self.until(offline)
        bootstrap.port = address.port
        await bootstrap.start()

        async def caught_up():
            return await source.get_tip_hash() == block.block_hash

        await self.until(caught_up)
        self.assertNotIn(address, peer.failures)
        await bootstrap.close()
        await self.until(offline)
        await bootstrap.start()

        async def connected():
            return bootstrap.node_id in peer.sessions

        await self.until(connected)

    async def test_restore_missing_tip_by_exact_hash(self):
        source, pa = await self.node("complete")
        store, pb = await self.node("damaged")
        block = Miner().build_next_block(await source.get_tip_block(), (), "ab" * 32)
        for node in (source, store):
            self.assertTrue(await node.submit_mined_block(block))
        with closing(sqlite3.connect(self.root / "damaged-shard.db")) as db:
            db.execute("DELETE FROM blocks WHERE height = 1")
            db.commit()
        wrong = Miner().build_next_block(block, (), "ab" * 32)
        with self.assertRaises(ValueError):
            await store.restore_tip(wrong, block.block_hash)
        await self.connect_stream(pa, pb)
        self.assertEqual((await store.get_tip_block()).to_bytes(), block.to_bytes())

    async def test_peers_with_missing_tips_stay_connected_until_recovery(self):
        source, healthy = await self.node("healthy")
        seed, bootstrap = await self.node("bootstrap")
        store, peer = await self.node("recovering", outbound_only=True)
        block = Miner().build_next_block(await source.get_tip_block(), (), "ab" * 32)
        for node in (source, seed, store):
            self.assertTrue(await node.submit_mined_block(block))
        for name in ("bootstrap", "recovering"):
            with closing(sqlite3.connect(self.root / f"{name}-shard.db")) as db:
                db.execute("DELETE FROM blocks WHERE height = 1")
                db.commit()
        mining = MiningService(store)
        request = GetBlockTemplateRequest(miner_address="ab" * 32)
        with self.assertRaises(GRPCError) as error:
            await mining.get_block_template(request)
        self.assertEqual(error.exception.status, Status.UNAVAILABLE)
        self.assertEqual(
            await bootstrap._respond({"type": "get_blocks", "hash": block.block_hash.hex()}),
            {"block": None},
        )

        peer.peers.add(bootstrap.advertised_peer)

        async def connected():
            return bootstrap.node_id in peer.sessions

        await self.until(connected)
        original_session = peer.sessions[bootstrap.node_id]
        bootstrap_session = bootstrap.sessions[peer.node_id]
        self.assertFalse(original_session.initialized)
        peer.peers.add(healthy.advertised_peer)

        async def recovered():
            return original_session.initialized and bootstrap_session.initialized

        await self.until(recovered)
        self.assertIs(peer.sessions[bootstrap.node_id], original_session)
        self.assertEqual((await store.get_tip_block()).to_bytes(), block.to_bytes())
        self.assertEqual((await seed.get_tip_block()).to_bytes(), block.to_bytes())
        template = await mining.get_block_template(request)
        self.assertEqual(Block.from_bytes(template.block).header.prev_hash, block.block_hash.hex())

    async def test_shorter_heavier_branch_syncs(self):
        fast, pa = await self.node("fast", bits=4)
        slow, pb = await self.node("slow", bits=4)
        miner = Miner()
        for store, times, recipient in (
            (fast, [100, 101, 102, 103], "ab" * 32),
            (slow, [100, 200, 300, 400, 500], "cd" * 32),
        ):
            for timestamp in times:
                with patch("core.miner.time", return_value=timestamp):
                    block = miner.build_next_block(await store.get_tip_block(), (), recipient)
                miner.mine(block)
                self.assertTrue(await store.submit_mined_block(block))
        await self.connect_stream(pa, pb)
        self.assertEqual((await slow.get_tip_header()).height, 4)
        self.assertEqual(await slow.get_tip_hash(), await fast.get_tip_hash())
        self.assertEqual((await slow.get_balance(bytes.fromhex("ab" * 32)))[0], 200)
        self.assertEqual((await slow.get_balance(bytes.fromhex("cd" * 32)))[0], 0)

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

    async def test_node_id_is_persisted_across_restarts(self):
        shard = f"unix:{self.root / 'id.sock'}"
        allocation = self.root / "id.json"
        allocation.write_text(
            json.dumps({"range_size": 4, "segment_size": 2, "shard_endpoints": [shard]})
        )
        await self.enterAsyncContext(shard_server(self.root / "id-shard.db", shard))
        cfg = NodeConfig(
            database_path=str(self.root / "id.db"),
            allocation_file=str(allocation),
            local_shard_port=0,
            genesis_file=self.genesis,
            genesis_difficulty_bits=0,
        )
        async with make_async_container(NodeProvider(cfg)) as first:
            first_id = (await first.get(NodeStore)).node_id
        async with make_async_container(NodeProvider(cfg)) as second:
            second_id = (await second.get(NodeStore)).node_id
        self.assertIsNotNone(first_id)
        self.assertEqual(first_id, second_id)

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
        store, peer = await self.node("inventory")
        transactions = [
            Transaction((), (TxOutput("aa" * 32, amount),)) for amount in range(1, 1026)
        ]
        async with store._blocks.engine.connect() as db:
            Mempool(db).publish({tx.tx_id: tx for tx in transactions})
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
                other.node_id in peer.sessions and not peer.sessions[other.node_id]._sync_pending
                for peer, other in ((pa, pb), (pb, pa))
            )

        await self.until(synced)
        return pa.sessions[pb.node_id]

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
        with (
            patch.object(pb, "_respond", side_effect=self.without_discovery(pb._respond)),
            patch.object(pb, "_announce_peer"),
        ):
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

    async def missed_transaction(self, store):
        unsigned = await store.prepare_transaction(self.public, "ab" * 32, 20)
        tx = replace(
            unsigned,
            inputs=tuple(
                replace(i, signature=self.key.sign(unsigned.signing_bytes()))
                for i in unsigned.inputs
            ),
        )
        with patch.object(store, "_publish"):
            await store.submit_transaction(tx)
        return tx

    async def test_outbound_only_peer_exchanges_data_without_advertise(self):
        a, pa = await self.node("public", node_name="seed")
        b, pb = await self.node("private-1", outbound_only=True, node_name="laptop")
        c, pc = await self.node("private-2", outbound_only=True, node_name="laptop")
        self.assertIsNone(pb.server)
        self.assertIsNone(pb.advertised_peer)
        await self.connect_stream(pa, pb)
        await self.connect_stream(pa, pc)
        self.assertEqual(pa.peers, set())
        self.assertEqual(await a.get_known_peers(), ())
        self.assertEqual(await pb._respond({"type": "peers"}), {"peers": []})
        self.assertEqual(pa.sessions[pb.node_id].peer_name, "laptop")
        self.assertEqual(pa.sessions[pc.node_id].peer_name, "laptop")
        self.assertNotEqual(pb.node_id, pc.node_id)

        block = Miner().build_next_block(await b.get_tip_block(), (), "ab" * 32)
        await b.submit_mined_block(block)

        async def first():
            return (await a.get_tip_header()).height == 1 and (await c.get_tip_header()).height == 1

        await self.until(first)
        child = Miner().build_next_block(block, (), "ab" * 32)
        await a.submit_mined_block(child)

        async def second():
            return (await b.get_tip_header()).height == 2 and pb.sessions[
                pa.node_id
            ].remote_tip == child.block_hash.hex()

        await self.until(second)

    async def test_new_peer_hint_connects_without_peer_poll(self):
        _, pa = await self.node("n1")
        _, pb = await self.node("n2")
        _, pc = await self.node("n3")
        await self.connect_stream(pb, pa)
        with patch.object(pb, "_respond", side_effect=self.without_discovery(pb._respond)):
            await self.connect_stream(pb, pc)

            async def connected():
                return pc.node_id in pa.sessions and pa.node_id in pc.sessions

            await self.until(connected)
            self.assertIn(pc.advertised_peer, await pa.store.get_known_peers())

    async def test_periodic_inventory_repairs_missed_broadcast(self):
        a, pa = await self.node("n3")
        b, pb = await self.node("n1")
        interval = float(os.environ.get("TEST_MEMPOOL_INTERVAL", "0.6"))
        pa.mempool_interval = interval
        pb.mempool_interval = interval * 2
        session = await self.connect_stream(pa, pb)
        messages = []

        async def trace(writer, msg):
            if msg.get("type") in ("MempoolInv", "GetTxs", "Txs", "GetMempool", "inventory"):
                messages.append(json.loads(json.dumps(msg)))
            await send(writer, msg)

        with patch("node.p2p.session.send", side_effect=trace):
            tx = await self.missed_transaction(a)
            await asyncio.sleep(0.18)
            self.assertIsNone(await b.pending_transaction(tx.tx_id))
            async with asyncio.timeout(interval + 5):
                while not await b.pending_transaction(tx.tx_id):
                    await asyncio.sleep(0.05)
            self.assertEqual([m["type"] for m in messages], ["MempoolInv", "GetTxs", "Txs"])
            self.assertEqual(messages[0]["ids"], [tx.tx_id])
            self.assertEqual(messages[1]["id"], tx.tx_id)
            self.assertIs(session, pa.sessions[pb.node_id])

    async def test_legacy_stream_keeps_polling(self):
        a, pa = await self.node("legacy")
        b, pb = await self.node("current")

        async def legacy(writer, msg):
            await send(
                writer, {k: v for k, v in msg.items() if k not in ("mempool_interval", "node_id")}
            )

        with patch("node.p2p.service.send", side_effect=legacy):
            pb.peers.add(pa.advertised_peer)

            async def synced():
                return (
                    str(pb.advertised_peer) in pa.sessions
                    and not pa.sessions[str(pb.advertised_peer)]._sync_pending
                    and str(pa.advertised_peer) in pb.sessions
                    and not pb.sessions[str(pa.advertised_peer)]._sync_pending
                )

            await self.until(synced)
            session = pa.sessions[str(pb.advertised_peer)]
            self.assertIsNone(session.remote_interval)
            tx = await self.missed_transaction(a)
            await self.until(lambda: b.pending_transaction(tx.tx_id))
            self.assertIs(session, pa.sessions[str(pb.advertised_peer)])

    async def test_initial_sync_pulls_preexisting_transaction(self):
        a, pa = await self.node("sender")
        b, pb = await self.node("empty")
        tx = await self.missed_transaction(a)
        await self.connect_stream(pa, pb)
        self.assertEqual(await b.pending_transaction(tx.tx_id), tx)

    async def test_explicit_pull_on_existing_connection(self):
        a, pa = await self.node("n3")
        b, pb = await self.node("n1")
        await self.connect_stream(pa, pb)
        session = pb.sessions[pa.node_id]
        tx = await self.missed_transaction(a)
        with patch.object(pa, "_respond", wraps=pa._respond) as respond:
            session.request_mempool()
            session.request_mempool()
            await self.until(lambda: b.pending_transaction(tx.tx_id))
            requests = [call.args[0]["type"] for call in respond.await_args_list]
            self.assertEqual(requests.count("GetMempool"), 1)
            self.assertEqual(requests.count("GetTxs"), 1)

    async def test_pull_after_two_missed_announcements(self):
        a, pa = await self.node("n3")
        b, pb = await self.node("n1")
        pa.mempool_interval = 0.35
        session = await self.connect_stream(pa, pb)

        async def drop(writer, msg):
            if msg.get("type") != "MempoolInv" or msg.get("reply"):
                await send(writer, msg)

        with (
            patch("node.p2p.session.send", side_effect=drop),
            patch.object(pa, "_respond", wraps=pa._respond) as respond,
        ):
            tx = await self.missed_transaction(a)
            await asyncio.sleep(0.4)
            self.assertIsNone(await b.pending_transaction(tx.tx_id))
            await self.until(lambda: b.pending_transaction(tx.tx_id))
            self.assertIn("GetMempool", [call.args[0]["type"] for call in respond.await_args_list])
            self.assertIs(session, pa.sessions[pb.node_id])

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
        self.assertIs(pa.sessions[pb.node_id], session)
        session.writer.close()

        async def reconnected():
            current = pa.sessions.get(pb.node_id)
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
        opposite = pb.sessions[pa.node_id]
        dropped = asyncio.Event()

        async def skip_ack(writer, message):
            if writer is opposite.writer and message.get("type") == "heartbeat_ack":
                dropped.set()
                return
            await send(writer, message)

        async def changed():
            return pa.sessions.get(pb.node_id) is not session

        with (
            patch("node.p2p.session.IO_TIMEOUT", 0.5),
            patch("node.p2p.session.send", side_effect=skip_ack),
        ):
            await asyncio.wait_for(dropped.wait(), 2)
            await self.until(changed)
        await self.connect_stream(pa, pb)
        self.assertIsNot(session, pa.sessions[pb.node_id])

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
                return pa.sessions.get(pb.node_id) is not session

            await self.until(disconnected)
        self.assertEqual((await b.get_tip_header()).height, 0)
        self.assertFalse(await b.has_block(second.block_hash))
        self.assertFalse(await b.has_block(wrong.block_hash))

    async def test_batch_block_sync_fetches_many_blocks_in_batches(self):
        a, pa = await self.node("batch_src")
        b, pb = await self.node("batch_dst")
        miner = Miner()
        tip = await a.get_tip_block()
        for _ in range(70):
            tip = miner.build_next_block(tip, (), "aa" * 32)
            self.assertTrue(await a.submit_mined_block(tip))

        requests = []
        original = pa._respond

        async def trace(request):
            requests.append(request["type"])
            return await original(request)

        with patch.object(pa, "_respond", side_effect=trace):
            await self.connect_stream(pa, pb)
            self.assertEqual((await b.get_tip_header()).block_hash, tip.block_hash)
            self.assertEqual((await b.get_tip_header()).height, 70)
        self.assertGreaterEqual(requests.count("blocks"), 2)
        self.assertEqual(requests.count("block"), 0)

    async def test_legacy_peer_without_batch_blocks_falls_back_to_single_block(self):
        a, pa = await self.node("legacy_src")
        b, pb = await self.node("legacy_dst")
        miner = Miner()
        tip = await a.get_tip_block()
        for _ in range(3):
            tip = miner.build_next_block(tip, (), "aa" * 32)
            self.assertTrue(await a.submit_mined_block(tip))

        async def strip_batch(writer, msg):
            await send(writer, {k: v for k, v in msg.items() if k != "batch_blocks"})

        requests = []
        original = pa._respond

        async def trace(request):
            requests.append(request["type"])
            return await original(request)

        with (
            patch("node.p2p.service.send", side_effect=strip_batch),
            patch.object(pa, "_respond", side_effect=trace),
        ):
            await self.connect_stream(pa, pb)
            self.assertEqual((await b.get_tip_header()).height, 3)
        self.assertEqual(requests.count("block"), 3)
        self.assertEqual(requests.count("blocks"), 0)

    async def test_chain_blocks_and_shard_details_expose_forks_and_metadata(self):
        a, _ = await self.node("fork_inspect")
        miner = Miner()
        genesis = await a.get_tip_block()
        b1 = miner.build_next_block(genesis, (), "aa" * 32)
        b2 = miner.build_next_block(b1, (), "aa" * 32)
        fork1 = miner.build_next_block(genesis, (), "bb" * 32)
        self.assertTrue(await a.submit_mined_block(b1))
        self.assertTrue(await a.submit_mined_block(b2))
        self.assertFalse(await a.accept_peer_block(fork1))

        blocks = await a.chain_blocks(limit=10)
        by_hash = {item["hash"]: item for item in blocks}
        self.assertIn(b2.block_hash.hex(), by_hash)
        self.assertIn(fork1.block_hash.hex(), by_hash)
        self.assertTrue(by_hash[b2.block_hash.hex()]["main"])
        self.assertFalse(by_hash[fork1.block_hash.hex()]["main"])
        self.assertEqual(by_hash[fork1.block_hash.hex()]["prev_hash"], genesis.block_hash.hex())

        details = await a.shard_details(block_limit=10)
        self.assertEqual(details["policy"]["range_size"], 4)
        self.assertEqual(details["policy"]["segment_size"], 2)
        self.assertEqual(len(details["shards"]), 1)
        shard = details["shards"][0]
        self.assertTrue(shard["online"])
        self.assertEqual(shard["blocks"], 4)
        self.assertEqual(shard["canonical_blocks"], 3)
        self.assertEqual(shard["fork_blocks"], 1)
        self.assertEqual(shard["min_height"], 0)
        self.assertEqual(shard["max_height"], 2)
        self.assertGreater(shard["sample_bytes"], 0)
        self.assertTrue(any(not item["main"] for item in shard["recent_blocks"]))
