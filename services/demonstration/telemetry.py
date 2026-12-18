"""Last report per node, kept independently of the scenario console."""

import os
import secrets
import time
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

router = APIRouter()
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Endpoint = Annotated[str, Field(min_length=1, max_length=320, pattern=r"^\S+$")]


class Activity(BaseModel, extra="forbid", strict=True):
    peer: Endpoint
    outbound: bool
    kind: Annotated[str, Field(pattern=r"^[A-Za-z_]{1,24}$")]
    ref: Digest | None = None
    at: Annotated[int, Field(ge=0, le=2**53 - 1)]


class Snapshot(BaseModel, extra="forbid", strict=True):
    id: Annotated[str, Field(min_length=1, max_length=320, pattern=r"\S")]
    address: Annotated[str, Field(max_length=320)]
    genesis: Digest
    height: Annotated[int, Field(ge=0, le=2**63 - 1)]
    tip: Digest
    mempool: Annotated[int, Field(ge=0)]
    activity: Annotated[list[Activity], Field(max_length=64)] | None = None
    sessions: Annotated[list[Endpoint], Field(max_length=32)] = []
    peers: Annotated[list[Endpoint], Field(max_length=32)]


class Registry:
    def __init__(self):
        self.nodes: dict[str, tuple[float, Snapshot]] = {}

    def list_nodes(self):
        now = time.monotonic()
        result = []
        for key, (seen, node) in sorted(self.nodes.items()):
            age = int(now - seen)
            if age >= 600:
                del self.nodes[key]
            else:
                result.append(
                    {**node.model_dump(exclude={"activity"}), "age": age, "online": age < 15}
                )
        return result

    def update(self, node: Snapshot):
        if node.id not in self.nodes and len(self.nodes) >= 256:
            self.list_nodes()
            if len(self.nodes) >= 256:
                raise HTTPException(429, "Слишком много нод")
        self.nodes[node.id] = time.monotonic(), node


@router.post("/api/nodes", status_code=204)
async def receive_node(request: Request, node: Snapshot):
    token = os.getenv("TELEMETRY_TOKEN")
    if request.headers.get("x-pm-node") != "1":
        raise HTTPException(403)
    if token:
        if not secrets.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()
        ):
            raise HTTPException(401)
    elif not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403)
    registry = request.app.state.registry
    registry.update(node)
    if node.activity:
        request.app.state.live.report(node, registry)


@router.get("/api/nodes")
async def list_nodes(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.registry.list_nodes()
