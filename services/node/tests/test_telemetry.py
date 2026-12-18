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
            telemetry_id="",
            http_host="",
            http_port=0,
            telemetry_url="",
            telemetry_token="",
        )

        class Store:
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
            telemetry_id="",
            http_host="",
            http_port=0,
            telemetry_url="",
            telemetry_token="",
        )

        class Store:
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
