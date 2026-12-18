import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from node.p2p.service import P2PService
from node.telemetry import HttpTelemetrySink, TelemetryService, report_nodes


class TelemetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_delivery_retries_batch_and_keeps_new_events(self):
        config = SimpleNamespace(
            advertised_peer="node:1",
            node_name="seed-1",
            http_host="",
            http_port=0,
            telemetry_url="",
            telemetry_token="",
        )

        class Store:
            node_id = "0123456789abcdef"

            async def canonical_summary(self):
                return bytes(32), 0, bytes(32)

            async def pending_count(self):
                return 0

        peer = P2PService(Store(), "127.0.0.1", 0, None)
        reports = []
        done = asyncio.Event()

        async def sink(snapshot):
            reports.append(list(snapshot["activity"]))
            if len(reports) == 1:
                peer.emit_activity("peer:1", True, "heartbeat", None)
            if len(reports) == 2:
                peer.emit_activity("peer:1", True, "heartbeat_ack", None)
                raise OSError("offline")
            if len(reports) == 4:
                done.set()

        real_sleep = asyncio.sleep

        async def short_sleep(delay):
            await real_sleep(0)

        with patch("node.telemetry.asyncio.sleep", short_sleep):
            task = asyncio.create_task(report_nodes(config, Store(), peer, sink=sink))
            try:
                await asyncio.wait_for(done.wait(), 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(reports[0], [])
        self.assertEqual([e["kind"] for e in reports[1]], ["heartbeat"])
        self.assertEqual(reports[2], reports[1])
        self.assertEqual([e["kind"] for e in reports[3]], ["heartbeat_ack"])
        self.assertEqual(peer._activity_observers, set())

    async def test_service_lifecycle_and_independent_observers(self):
        config = SimpleNamespace(
            advertised_peer="node:1",
            node_name="",
            http_host="",
            http_port=0,
            telemetry_url="",
            telemetry_token="",
        )

        class Store:
            node_id = "fedcba9876543210"

            async def canonical_summary(self):
                return bytes(32), 0, bytes(32)

            async def pending_count(self):
                return 0

        peer = P2PService(Store(), "127.0.0.1", 0, None)
        seen = []
        peer.on_activity = lambda *event: seen.append(event)

        async def sink(snapshot):
            pass

        service = TelemetryService(config, Store(), peer, sink=sink)
        await service.start()
        with self.assertRaises(RuntimeError):
            await service.start()
        peer.emit_activity("peer:1", True, "heartbeat", None)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(service.activity), 1)
        await service.close()
        await service.close()
        peer.emit_activity("peer:1", False, "heartbeat", None)
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(service.activity), 1)
        self.assertFalse(peer._activity_observers)

    async def test_http_sink_uses_configured_destination(self):
        sink = HttpTelemetrySink("https://example.test", "secret")
        snapshot = {"id": "node"}
        with patch("node.telemetry.post_snapshot") as post:
            await sink(snapshot)
        post.assert_called_once_with("https://example.test", "secret", snapshot)

    async def test_reports_shard_and_mining_activity(self):
        config = SimpleNamespace(
            advertised_peer=None,
            node_name="my-laptop",
            http_host="",
            http_port=0,
            telemetry_url="",
            telemetry_token="",
        )

        class Store:
            node_id = "aabbccddeeff0011"

            async def canonical_summary(self):
                return bytes(32), 2, bytes(32)

            async def pending_count(self):
                return 0

        class Storage:
            on_shard_activity = None

            async def shard_summary(self):
                return [{"endpoint": "shard:5401", "segments": ["0–1023"], "blocks": 3, "pending": 0}]

            async def chain_blocks(self, limit=48):
                return [
                    {
                        "height": 2,
                        "hash": "aa" * 32,
                        "prev_hash": "00" * 32,
                        "main": True,
                        "shard": "shard:5401",
                        "segment": "0–1023",
                        "tx_count": 1,
                    }
                ]

        class Mining:
            on_mining_activity = None

        storage = Storage()
        mining = Mining()
        snapshots = []
        done = asyncio.Event()

        async def sink(snapshot):
            snapshots.append(snapshot)
            if len(snapshots) == 1:
                storage.on_shard_activity("shard:5401", "PutBlock", 2, "aa" * 32)
                mining.on_mining_activity("bb" * 32, "SubmitBlock", 2, "aa" * 32)
            elif len(snapshots) == 2:
                done.set()

        service = TelemetryService(
            config, Store(), None, sink=sink, storage=storage, mining=mining
        )
        await service.start()
        try:
            await asyncio.wait_for(done.wait(), 2)
        finally:
            await service.close()
        self.assertIsNone(storage.on_shard_activity)
        self.assertIsNone(mining.on_mining_activity)
        second = snapshots[1]
        self.assertEqual(second["id"], "aabbccddeeff0011")
        self.assertEqual(second["name"], "my-laptop")
        self.assertEqual(second["address"], "")
        self.assertEqual([e["kind"] for e in second["activity"]], ["PutBlock", "SubmitBlock"])
        self.assertEqual(second["shards"][0]["writes"], 1)
        self.assertEqual(len(second["blocks"]), 1)
        self.assertEqual(second["blocks"][0]["height"], 2)
        self.assertTrue(second["miner"]["active"])
        self.assertEqual(second["miner"]["submitted"], 1)
