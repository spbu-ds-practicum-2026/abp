import asyncio
import json
import os
import secrets
import tempfile
import unittest
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import grpc
from core.block import Block
from core.miner import Miner
from dishka import make_async_container
from fastapi import HTTPException
from node.allocation import AllocationConfig
from node.config import NodeConfig
from node.di import NodeProvider
from node.p2p.address import PeerAddress
from node.p2p.service import P2PService
from node.store import NodeStore
from node.telemetry import report_nodes
from obs.checks import LiveChecks
from obs.live import LiveNetwork
from obs.live_scenarios import CATALOG, LiveScenarios
from obs.network import mining
from obs.telemetry import Registry, Snapshot, accept_snapshot
from shard.service import shard_server


class TestLive(unittest.IsolatedAsyncioTestCase):
    async def test_wallet_disabled_without_valid_config(self):
        live = LiveNetwork(Path("."))
        for raw in ("", "invalid"):
            with patch.dict(os.environ, DEMO_WALLET_KEY=raw):
                checks = LiveChecks(live)
                self.assertIsNone((await checks.inspect())["wallet"])
                with self.assertRaises(HTTPException) as error:
                    await checks.transfer()
                self.assertEqual(error.exception.status_code, 409)

    async def test_repeat_observes_delayed_transaction(self):
        scenarios = LiveScenarios(LiveChecks(LiveNetwork(Path("."))))
        scenarios.run["tx"] = "ab" * 32
        missing = {"status": "NOT_FOUND", "confirmations": 0}
        pending = {"status": "PENDING", "confirmations": 0}
        observations = AsyncMock(side_effect=[{1: missing, 2: missing}, {1: pending, 2: pending}])
        with patch.object(scenarios, "statuses", observations):
            outcome = await scenarios.retry_delivery()
        self.assertEqual(outcome["status"], "passed")
        self.assertEqual(outcome["data"]["attempts"], 2)


    async def test_block_check_reports_chain_change_as_inconclusive(self):
        live = LiveNetwork(Path("."))
        store = AsyncMock()
        store.canonical_summary.side_effect = [(b"old", 1, None), (b"new", 2, None)]
        store.canonical_hashes_at.return_value = {}
        store.pending_write.return_value = False
        live.nodes = {1: (store, None)}
        outcome = await LiveScenarios(LiveChecks(live)).validate()
        self.assertEqual(outcome["status"], "inconclusive")
        self.assertIn("изменилась", outcome["message"])

    async def test_block_check_fails_for_stable_missing_block(self):
        live = LiveNetwork(Path("."))
        store = AsyncMock()
        store.canonical_summary.return_value = (b"tip", 1, None)
        store.canonical_hashes_at.return_value = {}
        store.pending_write.return_value = False
        live.nodes = {1: (store, None)}
        outcome = await LiveScenarios(LiveChecks(live)).validate()
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["data"]["height"], 0)

    async def test_external_peer_and_two_local_nodes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        endpoint = f"unix:{root}/global.sock"
        await self.enterAsyncContext(shard_server(root / "global-shard.db", endpoint))
        cfg = NodeConfig(
            database_path=str(root / "global.db"),
            local_shard_port=0,
            allocation=AllocationConfig(4, 2, (endpoint,)),
            genesis_difficulty_bits=0,
        )
        container = await self.enterAsyncContext(make_async_container(NodeProvider(cfg)))
        store = await container.get(NodeStore)
        external = P2PService(store, "127.0.0.1", 0, None, interval=0.1, mempool_interval=0.2)
        await external.start()
        self.addAsyncCleanup(external.close)
        addr = PeerAddress("127.0.0.1", external.server.sockets[0].getsockname()[1])
        external.advertised_peer = addr
        self.enterContext(
            patch.dict(
                os.environ,
                DEMO_P2P_SEEDS=str(addr),
                DEMO_GENESIS_DIFFICULTY_BITS="0",
                DEMO_WALLET_KEY=secrets.token_hex(32),
                DEMO_TEST_AMOUNT="1",
                DEMO_TEST_RECIPIENT="cd" * 32,
                P2P_MEMPOOL_INTERVAL="0.2",
                DEMO_GENESIS_FILE="",
            )
        )
        live = LiveNetwork(root / "live")
        live.registry = Registry()
        cfg.advertised_peer = addr

        async def receive_report(snapshot):
            accept_snapshot(live.registry, live, Snapshot.model_validate(snapshot))

        reporter = asyncio.create_task(report_nodes(cfg, store, external, sink=receive_report))

        async def stop_reporter():
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)

        self.addAsyncCleanup(stop_reporter)
        self.addAsyncCleanup(live.stop)
        await live.start()
        self.assertIsNone(live.error)
        await live.start()

        async def converge(height):
            async with asyncio.timeout(12):
                while True:
                    state = await live.snapshot()
                    if len(external.sessions) == 2 and all(
                        len(n["connections"]) == 2
                        and n["height"] == height
                        and any(
                            c["address"] == str(addr) and c["height"] == height
                            for c in n["connections"]
                        )
                        for n in state["nodes"]
                    ):
                        break
                    await asyncio.sleep(0.05)
            self.assertEqual(
                {n["tip"] for n in state["nodes"]},
                {(await store.get_tip_header()).block_hash.hex()},
            )

        await converge(0)
        events = asyncio.Queue()
        live.listeners.add(events)
        self.addCleanup(live.listeners.discard, events)
        async with asyncio.timeout(12):
            while len(live.registry.nodes) < 3:
                await asyncio.sleep(0.05)
            observed = set()
            while len(observed) < 2:
                event = await events.get()
                if event.get("kind") in {"MempoolInv", "GetMempool"}:
                    src, dst = event["src"], event["dst"]
                    if str(addr) in (src, dst) and live.address(1) in (src, dst):
                        observed.add(src == str(addr))
        self.assertEqual(observed, {False, True})
        self.assertFalse(external.peers)
        checks = LiveChecks(live)
        first = Miner().build_next_block(await store.get_tip_block(), (), checks.address)
        await store.submit_mined_block(first)
        await converge(1)
        stream = await self.enterAsyncContext(aclosing(live.stream()))
        await anext(stream)
        preview = await checks.transfer()
        self.assertEqual(preview["recipient"], "cd" * 32)
        with self.assertRaises(HTTPException):
            await checks.transfer("0" * 64)
        self.assertEqual(await live.nodes[1][0].pending_count(), 0)
        scenarios = LiveScenarios(checks)
        self.addAsyncCleanup(scenarios.stop, force=True)
        started = scenarios.start("demo", preview["tx"])
        self.assertEqual(started["steps"][0]["status"], "active")
        async with asyncio.timeout(12):
            while not await live.nodes[2][0].pending_transaction(preview["tx"]):
                await asyncio.sleep(0.1)
        info = await checks.inspect()
        self.assertEqual({n["status"] for n in info["nodes"]}, {"PENDING"})
        endpoint = (await live.snapshot())["nodes"][0]["mining"]
        async with grpc.aio.insecure_channel(endpoint) as channel:
            miner = mining.MiningServiceStub(channel)
            async with asyncio.timeout(5):
                template = await miner.get_block_template(
                    mining.GetBlockTemplateRequest(miner_address="ab" * 32)
                )
                second = Block.from_bytes(template.block)
                self.assertTrue(Miner().mine(second))
                result = await miner.submit_mined_block(
                    mining.SubmitMinedBlockRequest(block=second.to_bytes())
                )
                self.assertTrue(result.canonical)
        node = live.address(1)
        digest = second.block_hash.hex()
        expected = {
            ("MempoolAccepted", node, node, preview["tx"]),
            ("GetBlockTemplate", node, "miner:1", None),
            ("SubmitBlock", "miner:1", node, None),
            ("PutBlock", node, "shard:1", digest),
            ("TipChanged", node, node, digest),
        }
        async with asyncio.timeout(5):
            while expected:
                line = await anext(stream)
                if not line.startswith("data: "):
                    continue
                event = json.loads(line.removeprefix("data: "))
                expected.discard(tuple(event.get(field) for field in ("kind", "src", "dst", "ref")))
                if event.get("kind") == "TipChanged" and event["ref"] == digest:
                    self.assertEqual(event["height"], 2)
                    self.assertEqual(event["transactions"], 1)
        await converge(2)
        self.assertTrue((await live.snapshot())["nodes"][0]["miner_active"])
        info = await checks.inspect()
        self.assertEqual({n["status"] for n in info["nodes"]}, {"CONFIRMED"})
        self.assertEqual((await store.get_balance(bytes.fromhex("cd" * 32)))[0], 1)
        state = await live.snapshot()
        self.assertTrue(all(node["chain_addresses"].get("cd" * 32) == "1" for node in state["nodes"]))
        self.assertTrue(state["nodes"][0]["miner"]["active"])
        self.assertGreaterEqual(state["nodes"][0]["miner"]["submitted"], 1)
        self.assertTrue(state["nodes"][0]["shards"])
        self.assertGreaterEqual(state["nodes"][0]["shards"][0]["blocks"], 3)
        self.assertGreaterEqual(state["nodes"][0]["shards"][0]["writes"], 1)
        async with asyncio.timeout(12):
            await scenarios.task
        outcome = scenarios.snapshot()
        self.assertEqual(outcome["status"], "passed", outcome)
        self.assertEqual([step["status"] for step in outcome["steps"]], ["done"] * 4)
        self.assertEqual(outcome["results"][0]["data"]["hash"], digest)
        self.assertEqual(scenarios.start("all", preview["tx"])["status"], "running")
        await scenarios.task
        outcome = scenarios.snapshot()
        self.assertEqual(outcome["status"], "inconclusive")
        reports = {row["case"]: row for row in outcome["results"]}
        self.assertEqual(tuple(reports), ("1", "2", "3", "4"))
        for case in set(CATALOG) - {*reports, "all", "demo"}:
            scenarios.start(case, preview["tx"])
            await scenarios.task
            reports[case] = scenarios.snapshot()["results"][0]
        for case in ("1", "2", "4", "nodes", "i1", "i3", "i4", "i5"):
            self.assertEqual(reports[case]["status"], "passed", reports[case])
        for case in ("2b", "3", "i2"):
            self.assertEqual(reports[case]["status"], "inconclusive", reports[case])
        self.assertEqual(reports["1"]["data"]["blocks"], {1: 2, 2: 2})
        await converge(2)
        # Verify chain blocks, shard inspection, and individual local node stop/start.
        state = await live.snapshot()
        self.assertEqual([n["running"] for n in state["local_nodes"]], [True, True])
        self.assertGreaterEqual(len(state["nodes"][0]["blocks"]), 3)
        details = await live.shard_details(1, block_limit=10)
        self.assertEqual(details["node"], "Node 1")
        self.assertTrue(details["shards"][0]["online"])
        self.assertGreaterEqual(details["shards"][0]["canonical_blocks"], 3)
        self.assertGreater(details["shards"][0]["sample_bytes"], 0)
        inspected = await live.inspect_block(1, digest)
        self.assertIsNotNone(inspected)
        self.assertEqual(inspected["height"], 2)
        self.assertTrue(inspected["main"])
        self.assertEqual(inspected["transactions_count"], 2)

        await live.stop_node(2)
        partial = await live.snapshot()
        self.assertTrue(partial["running"])
        self.assertEqual([n["index"] for n in partial["nodes"]], [1])
        self.assertEqual([n["running"] for n in partial["local_nodes"]], [True, False])
        third = Miner().build_next_block(await store.get_tip_block(), (), checks.address)
        await store.submit_mined_block(third)
        async with asyncio.timeout(12):
            while (await live.nodes[1][0].get_tip_header()).height < 3:
                await asyncio.sleep(0.05)
        await live.start_node(2)
        await converge(3)

        await live.stop()
        self.assertFalse((await live.snapshot())["running"])
        async with asyncio.timeout(5):
            while external.sessions:
                await asyncio.sleep(0.05)
        await live.start()
        self.assertIsNone(live.error)
        await converge(3)

        delayed = await checks.transfer()
        scenarios.start("2b", delayed["tx"])
        async with asyncio.timeout(12):
            while True:
                event = await events.get()
                if event.get("kind") == "ScenarioProbe" and event.get("ref") == delayed["tx"]:
                    break
            await checks.transfer(delayed["tx"])
            await scenarios.task
        retry = scenarios.snapshot()["results"][0]
        self.assertEqual(retry["status"], "passed", retry)
        self.assertGreater(retry["data"]["attempts"], 1)

        # A reorganization can publish only the new tip, skipping the competing height.
        alternative = Miner().build_next_block(second, (), "ef" * 32)
        extension = Miner().build_next_block(alternative, (), "ef" * 32)
        await asyncio.gather(*(peer.close() for _, peer in live.nodes.values()))
        for local_store, _ in live.nodes.values():
            self.assertFalse(await local_store.accept_peer_block(alternative))
            self.assertTrue(await local_store.accept_peer_block(extension))
        for history in live.tip_history.values():
            self.assertIn((3, third.block_hash), history)
            self.assertNotIn((3, alternative.block_hash), history)
        for case in ("3", "i2"):
            scenarios.start(case, None)
            await scenarios.task
            row = scenarios.snapshot()["results"][0]
            self.assertEqual(row["status"], "passed", row)
        self.assertEqual(
            set(row["data"]["competing"][3]), {third.block_hash.hex(), alternative.block_hash.hex()}
        )
