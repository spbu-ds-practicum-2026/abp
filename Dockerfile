FROM ghcr.io/astral-sh/uv:0.13.12 AS uv
FROM python:3.14-slim-trixie AS dependencies

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app

# Resolve dependencies before copying sources so source changes preserve this layer.
COPY pyproject.toml uv.lock .python-version ./
COPY services/core/pyproject.toml services/core/pyproject.toml
COPY services/node/pyproject.toml services/node/pyproject.toml
COPY services/shard/pyproject.toml services/shard/pyproject.toml
COPY services/miner/pyproject.toml services/miner/pyproject.toml
COPY services/obs/backend/pyproject.toml services/obs/backend/pyproject.toml

FROM dependencies AS shard-source
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --package shard --no-install-workspace
COPY proto/pmwallet/storage/ proto/pmwallet/storage/
COPY services/shard/src/ services/shard/src/
RUN uv run --locked --no-sync python -m grpc_tools.protoc -I shard/generated=proto \
    --python_out=services/shard/src --grpc_python_out=services/shard/src \
    shard/generated/pmwallet/storage/v1/shard.proto

FROM shard-source AS install-shard
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package shard

FROM shard-source AS node-source
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --package node --no-install-workspace
COPY proto/pmwallet/v1/ proto/pmwallet/v1/
COPY proto/pmwallet/mining/ proto/pmwallet/mining/
COPY services/core/src/ services/core/src/
COPY services/node/src/ services/node/src/
RUN mkdir -p services/node/src/node/grpc/generated \
    && uv run --locked --no-sync python -m grpc_tools.protoc -I proto \
    --python_betterproto2_out=services/node/src/node/grpc/generated \
    --python_betterproto2_opt=server_generation=async \
    proto/pmwallet/v1/node.proto proto/pmwallet/mining/v1/mining.proto

FROM node-source AS install-node
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package node

FROM node-source AS install-obs
COPY services/obs/backend/src/ services/obs/backend/src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package obs

FROM dependencies AS install-miner
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --package miner --no-install-workspace
COPY proto/pmwallet/mining/ proto/pmwallet/mining/
COPY services/core/src/ services/core/src/
COPY services/miner/src/ services/miner/src/
RUN uv run --locked --no-sync python -m grpc_tools.protoc -I proto \
    --python_betterproto2_out=services/miner/src/miner/grpc/generated \
    --python_betterproto2_opt=server_generation=async \
    proto/pmwallet/mining/v1/mining.proto
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package miner

FROM python:3.14-slim-trixie AS runtime
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
WORKDIR /data

FROM runtime AS shard
COPY --from=install-shard /opt/venv /opt/venv
STOPSIGNAL SIGINT
EXPOSE 5101
CMD ["python", "-m", "shard"]

FROM runtime AS node
COPY --from=install-node /opt/venv /opt/venv
EXPOSE 8000 5051 5052
CMD ["python", "-m", "node"]

FROM node:22-bookworm-slim AS build-obs-ui
WORKDIR /app/services/obs/frontend
COPY services/obs/frontend/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY services/obs/frontend/ ./
RUN npm run build

FROM rust:1.98-bookworm AS build-client
RUN apt-get update && apt-get install -y --no-install-recommends protobuf-compiler && rm -rf /var/lib/apt/lists/*
WORKDIR /app/services/client
COPY services/client/Cargo.toml services/client/Cargo.lock services/client/build.rs ./
COPY services/client/src/ src/
COPY proto/pmwallet/v1/node.proto /app/proto/pmwallet/v1/node.proto
RUN cargo build --locked --release

FROM runtime AS obs
COPY --from=install-obs /opt/venv /opt/venv
COPY --from=build-obs-ui /app/services/obs/frontend/dist/ /app/services/obs/frontend/dist/
COPY --from=build-client /app/services/client/target/release/client /usr/local/bin/pmwallet-cli
WORKDIR /app
ENV DEMO_HOST=0.0.0.0 PYTHONDONTWRITEBYTECODE=1 OBS_FRONTEND_DIST=/app/services/obs/frontend/dist PMWALLET_CLI=/usr/local/bin/pmwallet-cli
EXPOSE 8787
CMD ["python", "-m", "obs"]

FROM runtime AS miner
COPY --from=install-miner /opt/venv /opt/venv
STOPSIGNAL SIGINT
CMD ["python", "-m", "miner"]
