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
        current = Snapshot(**{**old.model_dump(), "sessions": ["localhost:6103"]})
        registry = Registry()
        registry.update(current)
        self.assertEqual(registry.list_nodes()[0]["sessions"], ["localhost:6103"])

    def test_reject_bad_data(self):
        with self.assertRaises(ValidationError):
            snapshot("A", -1)
        with self.assertRaises(ValidationError):
            snapshot("   ")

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
