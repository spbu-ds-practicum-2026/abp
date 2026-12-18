import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from .telemetry import Registry, Snapshot, receive_node


def snapshot(name, height=0):
    return Snapshot(
        id=name,
        address="localhost:6101",
        genesis="0" * 64,
        height=height,
        tip="a" * 64,
        mempool=2,
        peers=["localhost:6102"],
    )


class TelemetryTest(unittest.IsolatedAsyncioTestCase):
    def test_update_timeout_reconnect_and_expiry(self):
        registry = Registry()
        with patch("services.demonstration.telemetry.time") as clock:
            clock.monotonic.return_value = 0
            registry.update(snapshot("A"))
            registry.update(snapshot("B"))
            clock.monotonic.return_value = 15
            registry.update(snapshot("B", 3))
            a, b = registry.list_nodes()
            self.assertFalse(a["online"])
            self.assertTrue(b["online"])
            self.assertEqual(b["height"], 3)
            registry.update(snapshot("A", 4))
            self.assertTrue(registry.list_nodes()[0]["online"])
            clock.monotonic.return_value = 615
            self.assertEqual(registry.list_nodes(), [])

    def test_discovery_is_not_a_session(self):
        old = snapshot("A")
        self.assertEqual(old.sessions, [])
        self.assertEqual(old.name, "")
        current = Snapshot(**{**old.model_dump(), "name": "Node A", "sessions": ["localhost:6103"]})
        registry = Registry()
        registry.update(current)
        entry = registry.list_nodes()[0]
        self.assertEqual(entry["name"], "Node A")
        self.assertEqual(entry["sessions"], ["localhost:6103"])

    def test_reject_bad_data(self):
        with self.assertRaises(ValidationError):
            snapshot("A", -1)
        with self.assertRaises(ValidationError):
            snapshot("   ")

    def test_accepts_chain_blocks_and_enriched_shards(self):
        enriched = Snapshot(
            **{
                **snapshot("A", 3).model_dump(),
                "shards": [
                    {
                        "endpoint": "127.0.0.1:5401",
                        "segments": ["0–1023"],
                        "blocks": 4,
                        "canonical_blocks": 3,
                        "fork_blocks": 1,
                        "min_height": 0,
                        "max_height": 2,
                        "pending": 0,
                        "range_size": 4096,
                        "segment_size": 1024,
                        "writes": 4,
                        "reads": 2,
                    }
                ],
                "blocks": [
                    {
                        "height": 0,
                        "hash": "0" * 64,
                        "prev_hash": None,
                        "main": True,
                        "shard": "127.0.0.1:5401",
                        "segment": "0–1023",
                        "tx_count": 0,
                    },
                    {
                        "height": 1,
                        "hash": "b" * 64,
                        "prev_hash": "0" * 64,
                        "main": False,
                        "shard": "127.0.0.1:5401",
                        "segment": "0–1023",
                        "tx_count": None,
                    },
                ],
            }
        )
        registry = Registry()
        registry.update(enriched)
        (entry,) = registry.list_nodes()
        self.assertEqual(entry["shards"][0]["fork_blocks"], 1)
        self.assertEqual(len(entry["blocks"]), 2)
        self.assertFalse(entry["blocks"][1]["main"])

    async def test_remote_writes_require_token(self):
        app = FastAPI()
        app.state.registry = Registry()
        scope = {
            "type": "http",
            "app": app,
            "client": ("192.0.2.1", 1234),
            "headers": [(b"x-pm-node", b"1")],
        }
        with patch.dict(os.environ, TELEMETRY_TOKEN=""):
            with self.assertRaises(HTTPException) as error:
                await receive_node(Request(scope), snapshot("A"))
            self.assertEqual(error.exception.status_code, 403)
            os.environ["TELEMETRY_TOKEN"] = "test"
            with self.assertRaises(HTTPException) as error:
                await receive_node(Request(scope), snapshot("A"))
            self.assertEqual(error.exception.status_code, 401)
            scope["headers"].append((b"authorization", b"Bearer test"))
            await receive_node(Request(scope), snapshot("A"))
            self.assertEqual(len(app.state.registry.list_nodes()), 1)
