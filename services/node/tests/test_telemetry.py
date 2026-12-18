import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from node.telemetry import report_nodes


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

        peer = SimpleNamespace(sessions={}, peers=set(), on_activity=None)
        reports = []
        done = asyncio.Event()

        async def sink(snapshot):
            reports.append(list(snapshot["activity"]))
            if len(reports) == 1:
                peer.on_activity("peer:1", True, "heartbeat", None)
            if len(reports) == 2:
                peer.on_activity("peer:1", True, "heartbeat_ack", None)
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
        self.assertIsNone(peer.on_activity)
