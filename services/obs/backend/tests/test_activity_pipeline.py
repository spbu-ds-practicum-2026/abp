import asyncio
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from obs.live import LiveNetwork
from obs.telemetry import Registry, Snapshot, accept_snapshot


def report(address, peer, outbound):
    return Snapshot(
        id=address,
        address=address,
        genesis="0" * 64,
        height=0,
        tip="a" * 64,
        mempool=0,
        peers=[],
        sessions=[],
        activity=[
            {
                "peer": peer,
                "outbound": outbound,
                "kind": "heartbeat",
                "ref": None,
                "at": 123,
            }
        ],
    )


class ActivityPipelineTest(unittest.TestCase):
    def test_local_and_remote_use_same_routing_and_deduplication(self):
        live = LiveNetwork(Path("/tmp"))
        live.offset = 0
        live.nodes = {1: (None, SimpleNamespace(advertised_peer="local.example:6101"))}
        queue = asyncio.Queue()
        live.listeners.add(queue)
        registry = Registry()
        registry.nodes["local.example:6101"] = (
            time.monotonic(),
            report("local.example:6101", "remote:6001", True),
        )
        registry.nodes["remote:6001"] = (
            time.monotonic(),
            report("remote:6001", "local.example:6101", False),
        )
        accept_snapshot(registry, live, report("local.example:6101", "remote:6001", True))
        accept_snapshot(registry, live, report("remote:6001", "local.example:6101", False))
        self.assertEqual(queue.qsize(), 1)
        self.assertEqual(queue.get_nowait()["src"], "127.0.0.1:6101")
        accept_snapshot(registry, live, report("remote:6001", "local.example:6101", True))
        accept_snapshot(registry, live, report("local.example:6101", "remote:6001", False))
        self.assertEqual(queue.qsize(), 1)
        self.assertEqual(queue.get_nowait()["dst"], "127.0.0.1:6101")

    def test_node_id_routing_without_advertised_address(self):
        live = LiveNetwork(Path("/tmp"))
        live.offset = 0
        live.nodes = {1: (None, SimpleNamespace(node_id="local-id-1", advertised_peer=None))}
        queue = asyncio.Queue()
        live.listeners.add(queue)
        registry = Registry()
        local_snap = Snapshot(
            id="local-id-1",
            name="Node 1",
            address="",
            genesis="0" * 64,
            height=0,
            tip="a" * 64,
            mempool=0,
            peers=[],
            sessions=["remote-id-1"],
            activity=[{"peer": "remote-id-1", "outbound": True, "kind": "push_block", "ref": None, "at": 1}],
        )
        remote_snap = Snapshot(
            id="remote-id-1",
            name="Moscow Seed",
            address="seed.example:6001",
            genesis="0" * 64,
            height=0,
            tip="a" * 64,
            mempool=0,
            peers=[],
            sessions=["local-id-1"],
            activity=[{"peer": "local-id-1", "outbound": False, "kind": "push_block", "ref": None, "at": 2}],
        )
        accept_snapshot(registry, live, remote_snap)
        accept_snapshot(registry, live, local_snap)
        # First remote inbound (before local was in registry) + local outbound, then remote inbound deduplicated
        while not queue.empty():
            queue.get_nowait()
        accept_snapshot(registry, live, local_snap)
        accept_snapshot(registry, live, remote_snap)
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event["src"], "127.0.0.1:6101")
        self.assertEqual(event["dst"], "seed.example:6001")
