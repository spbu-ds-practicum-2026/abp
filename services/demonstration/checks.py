"""Read production node state and submit only the server-configured test transfer."""

import hashlib
import os
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, HTTPException, Request, Response

from .scenarios import sign

checks_router = APIRouter()


class LiveChecks:
    def __init__(self, live):
        self.live = live
        self.key = None
        self.last_tx = None
        self.error = None
        raw = os.getenv("DEMO_WALLET_KEY", "").strip()
        if not raw:
            return
        try:
            key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))
            self.public = key.public_key().public_bytes_raw()
            self.address = hashlib.sha256(self.public).hexdigest()
            self.recipient = os.getenv("DEMO_TEST_RECIPIENT", "").strip().lower() or self.address
            self.amount = int(os.getenv("DEMO_TEST_AMOUNT", "1"))
            if not re.fullmatch("[0-9a-f]{64}", self.recipient) or not 0 < self.amount < 2**64:
                raise ValueError
            self.key = key
        except ValueError:
            self.error = "Проверьте настройки тестового кошелька на сервере"

    async def inspect(self):
        async with self.live.lock:
            rows = []
            for i, (store, peer) in self.live.nodes.items():
                genesis, height, tip = await store.canonical_summary()
                row = {
                    "id": f"Node {i}",
                    "genesis": genesis.hex(),
                    "height": height,
                    "tip": tip.hex(),
                    "sessions": len(peer.sessions),
                }
                if self.key:
                    balance, _ = await store.get_balance(bytes.fromhex(self.address))
                    row["balance"] = str(balance)
                if self.last_tx:
                    status, count = await store.get_transaction_status(self.last_tx)
                    row.update(status=status.name, confirmations=count)
                rows.append(row)
            return {
                "nodes": rows,
                "wallet": self.address if self.key else None,
                "error": self.error,
                "tx": self.last_tx,
            }

    async def transfer(self, expected=None):
        async with self.live.lock:
            if not self.key:
                raise HTTPException(409, self.error or "Кошелёк не настроен")
            if not self.live.nodes:
                raise HTTPException(409, "Запустите ноды P2P")
            store, peer = self.live.nodes[1]
            genesis, _, tip = await store.canonical_summary()
            if not any(s.initialized and s.remote_tip == tip.hex() for s in peer.sessions.values()):
                raise HTTPException(409, "У Node 1 нет синхронизированного пира")
            try:
                unsigned = await store.prepare_transaction(self.public, self.recipient, self.amount)
                tx = sign(unsigned, self.key)
                if expected is not None:
                    if expected != tx.tx_id:
                        raise HTTPException(409, "Транзакция изменилась. Повторите проверку")
                    self.last_tx = await store.submit_transaction(tx)
                return {
                    "sender": self.address,
                    "recipient": self.recipient,
                    "amount": str(self.amount),
                    "genesis": genesis.hex(),
                    "tx": tx.tx_id,
                }
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc


@checks_router.get("/api/checks")
async def inspect_nodes(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.checks.inspect()


def operator(request: Request):
    if request.headers.get("x-pm-demo") != "1":
        raise HTTPException(403)
    return request.app.state.checks


@checks_router.post("/api/checks/preview")
async def preview(request: Request):
    return await operator(request).transfer()


@checks_router.post("/api/checks/send/{tx_id}")
async def send(request: Request, tx_id: str):
    return await operator(request).transfer(tx_id)
