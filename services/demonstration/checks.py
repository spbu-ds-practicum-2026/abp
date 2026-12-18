"""Read production node state and submit only the server-configured test transfer."""

import asyncio
import hashlib
import os
import re

import grpc
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, HTTPException, Request, Response
from node.grpc.service import transaction_from_message, transaction_to_message

from .network import rpc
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
            index = 1 if 1 in self.live.nodes else min(self.live.nodes)
            store, peer = self.live.nodes[index]
            genesis, _, tip = await store.canonical_summary()
            if not any(s.initialized and s.remote_tip == tip.hex() for s in peer.sessions.values()):
                raise HTTPException(409, f"У Node {index} нет синхронизированного пира")
            client = self.live.clients[index]
            node = self.live.address(index)
            try:
                async with asyncio.timeout(4):
                    response = await client.prepare_transaction(
                        rpc.PrepareTransactionRequest(
                            sender_public_key=self.public,
                            recipient_address=self.recipient,
                            amount=self.amount,
                        )
                    )
                unsigned = transaction_from_message(response.unsigned_transaction)
                tx = sign(unsigned, self.key)
                if expected is None:
                    self.live.emit("client:wallet", node, "PrepareTransaction", tx.tx_id)
                else:
                    if expected != tx.tx_id:
                        raise HTTPException(409, "Транзакция изменилась. Повторите проверку")
                    async with asyncio.timeout(4):
                        result = await client.submit_transaction(
                            rpc.SubmitTransactionRequest(
                                signed_transaction=transaction_to_message(tx)
                            )
                        )
                    self.last_tx = result.tx_id
                    self.live.emit("client:wallet", node, "SubmitTransaction", self.last_tx)
                return {
                    "sender": self.address,
                    "recipient": self.recipient,
                    "amount": str(self.amount),
                    "genesis": genesis.hex(),
                    "tx": tx.tx_id,
                }
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except TimeoutError as exc:
                raise HTTPException(503, "Нода не вернула результат gRPC вовремя") from exc
            except grpc.aio.AioRpcError as exc:
                if exc.code() in (
                    grpc.StatusCode.INVALID_ARGUMENT,
                    grpc.StatusCode.FAILED_PRECONDITION,
                ):
                    raise HTTPException(409, exc.details()) from exc
                raise HTTPException(503, "Нода не вернула результат gRPC") from exc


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
