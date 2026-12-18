"""Exercise the actual node sender and the public dashboard over a private TLS socket."""

import base64
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from node.telemetry import post_snapshot

from .access import public_domain
from .test_telemetry import snapshot


def certificate(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


class PublicDashboard(unittest.TestCase):
    def test_fail_closed(self):
        with patch.dict(os.environ, {"DEMO_HOST": "0.0.0.0"}, clear=True):
            for domain in ("", "https://demo.example.org", "*", "demo.example.org"):
                os.environ["DEMO_DOMAIN"] = domain
                with self.assertRaises(ValueError):
                    public_domain()

    def test_https_sender_and_dashboard(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        certificate(folder)
        password, token = secrets.token_hex(24), secrets.token_hex(24)
        env = os.environ | {
            "DEMO_DOMAIN": "demo.example.org",
            "DEMO_LIVE_AUTO": "0",
            "DEMO_PASSWORD": password,
            "TELEMETRY_TOKEN": token,
        }
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"https://localhost:{sock.getsockname()[1]}"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "services.demonstration.app:app",
                "--loop",
                "asyncio",
                "--fd",
                str(sock.fileno()),
                "--ssl-keyfile",
                str(folder / "key.pem"),
                "--ssl-certfile",
                str(folder / "cert.pem"),
                "--log-level",
                "error",
                "--no-access-log",
            ],
            env=env,
            pass_fds=(sock.fileno(),),
        )
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.terminate)
        self.enterContext(
            patch.dict(os.environ, SSL_CERT_FILE=str(folder / "cert.pem"), NO_PROXY="localhost")
        )
        auth = "Basic " + base64.b64encode(f"demo:{password}".encode()).decode()

        def request(path, authorization="", host="demo.example.org", method="GET"):
            req = Request(
                url + path, headers={"Host": host, "Authorization": authorization}, method=method
            )
            return urlopen(req, timeout=5, context=ssl.create_default_context())

        deadline = time.monotonic() + 12
        while True:
            try:
                with request("/health") as r:
                    self.assertEqual(r.status, 200)
                break
            except TimeoutError, URLError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
        for path, method in [
            ("/", "GET"),
            ("/api/nodes", "GET"),
            ("/api/events", "GET"),
            ("/api/live", "GET"),
            ("/api/checks", "GET"),
            ("/api/checks/scenarios", "GET"),
            ("/api/checks/scenarios", "POST"),
            ("/api/checks/scenarios/stop", "POST"),
            ("/api/checks/scenarios/demo/" + "ab" * 32, "POST"),
            ("/api/checks/preview", "POST"),
            ("/api/checks/send/abc", "POST"),
            ("/api/live/start", "POST"),
            ("/api/live/stop", "POST"),
            ("/api/live/nodes/1/stop", "POST"),
            ("/api/live/nodes/1/start", "POST"),
            ("/api/live/nodes/1/shards", "GET"),
            ("/api/live/nodes/1/blocks/" + "ab" * 32, "GET"),
            ("/api/control/1", "POST"),
        ]:
            with self.assertRaises(HTTPError) as err:
                request(path, "Bearer " + token, method=method)
            err.exception.close()
            self.assertEqual(err.exception.code, 401)
        with self.assertRaises(HTTPError) as err:
            request("/", auth, "untrusted.example.org")
        err.exception.close()
        self.assertEqual(err.exception.code, 400)
        with request("/", auth) as r:
            self.assertIn(b"PM Wallet", r.read())
        with request("/api/checks/scenarios", auth) as r:
            data = json.load(r)
            self.assertEqual(data["status"], "ready")
            self.assertEqual(len(data["catalog"]), 13)
        payload = snapshot("node-1", 42).model_dump()
        with self.assertRaises(HTTPError) as err:
            post_snapshot(url, password, payload)
        err.exception.close()
        self.assertEqual(err.exception.code, 401)
        post_snapshot(url, token, payload)
        with request("/api/nodes", auth) as r:
            (node,) = json.load(r)
            self.assertEqual(node["height"], 42)
            self.assertTrue(node["online"])
