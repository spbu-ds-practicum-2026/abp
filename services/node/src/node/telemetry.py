"""Optional outbound snapshots. Monitoring failures must not stop consensus."""

import asyncio
import json
from urllib.request import HTTPRedirectHandler, Request, build_opener

import structlog

from node.config import NodeConfig
from node.p2p.service import P2PService
from node.store import NodeStore

log = structlog.get_logger("node.telemetry")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_snapshot(url: str, token: str, snapshot: dict) -> None:
    request = Request(
        url.rstrip("/") + "/api/nodes",
        data=json.dumps(snapshot).encode(),
        headers={"Content-Type": "application/json", "X-PM-Node": "1"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with build_opener(NoRedirect).open(request, timeout=3):
        pass


async def report_nodes(config: NodeConfig, store: NodeStore, p2p: P2PService | None) -> None:
    address = str(config.advertised_peer) if config.advertised_peer else ""
    node_id = config.telemetry_id.strip() or address or f"{config.http_host}:{config.http_port}"
    failed = False
    while True:
        try:
            genesis, height, tip = await store.canonical_summary()
            snapshot = {
                "id": node_id,
                "address": address,
                "genesis": genesis.hex(),
                "height": height,
                "tip": tip.hex(),
                "mempool": await store.pending_count(),
                "peers": sorted(map(str, p2p.peers)) if p2p else [],
            }
            await asyncio.to_thread(
                post_snapshot, config.telemetry_url, config.telemetry_token, snapshot
            )
            if failed:
                log.info("Telemetry restored")
            failed = False
        except Exception as exc:  # noqa: BLE001 - isolate monitoring from node failures
            if not failed:
                log.warning("Telemetry unavailable", error=str(exc))
            failed = True
        await asyncio.sleep(3)
