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


class ShardInfo(BaseModel, extra="forbid", strict=True):
    endpoint: Endpoint
    segments: Annotated[list[Annotated[str, Field(max_length=64)]], Field(max_length=64)] = []
    blocks: Annotated[int, Field(ge=0)] = 0
    canonical_blocks: Annotated[int, Field(ge=0)] = 0
    fork_blocks: Annotated[int, Field(ge=0)] = 0
    min_height: Annotated[int, Field(ge=0)] | None = None
    max_height: Annotated[int, Field(ge=0)] | None = None
    pending: Annotated[int, Field(ge=0)] = 0
    range_size: Annotated[int, Field(ge=1)] | None = None
    segment_size: Annotated[int, Field(ge=1)] | None = None
    writes: Annotated[int, Field(ge=0)] = 0
    reads: Annotated[int, Field(ge=0)] = 0
    last_op: Annotated[str, Field(max_length=24)] | None = None
    last_height: Annotated[int, Field(ge=0)] | None = None


class ChainBlockInfo(BaseModel, extra="forbid", strict=True):
    height: Annotated[int, Field(ge=0, le=2**63 - 1)]
    hash: Digest
    prev_hash: Digest | None = None
    main: bool = True
    shard: Endpoint | None = None
    segment: Annotated[str, Field(max_length=64)] | None = None
    tx_count: Annotated[int, Field(ge=0)] | None = None


class MinerInfo(BaseModel, extra="forbid", strict=True):
    active: bool = False
    templates: Annotated[int, Field(ge=0)] = 0
    submitted: Annotated[int, Field(ge=0)] = 0
    last_height: Annotated[int, Field(ge=0)] | None = None


class Snapshot(BaseModel, extra="forbid", strict=True):
    id: Annotated[str, Field(min_length=1, max_length=320, pattern=r"\S")]
    name: Annotated[str, Field(max_length=320)] = ""
    address: Annotated[str, Field(max_length=320)]
    genesis: Digest
    height: Annotated[int, Field(ge=0, le=2**63 - 1)]
    tip: Digest
    mempool: Annotated[int, Field(ge=0)]
    activity: Annotated[list[Activity], Field(max_length=64)] | None = None
    sessions: Annotated[list[Endpoint], Field(max_length=32)] = []
    peers: Annotated[list[Endpoint], Field(max_length=32)]
    shards: Annotated[list[ShardInfo], Field(max_length=32)] | None = None
    blocks: Annotated[list[ChainBlockInfo], Field(max_length=128)] | None = None
    miner: MinerInfo | None = None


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


def accept_snapshot(registry: Registry, live, node: Snapshot):
    """Process local and HTTP reports through the same pipeline."""
    registry.update(node)
    if node.activity and live is not None:
        live.report(node, registry)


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
    accept_snapshot(request.app.state.registry, getattr(request.app.state, "live", None), node)


@router.get("/api/nodes")
async def list_nodes(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.registry.list_nodes()
