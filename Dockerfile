FROM ghcr.io/astral-sh/uv:0.13.12 AS uv
FROM python:3.14-slim-trixie AS build

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
COPY services/ services/
COPY proto/ proto/

# Generate the gRPC modules with the same compiler versions as local development.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --all-packages
RUN uv run --locked --no-sync python -m grpc_tools.protoc -I shard/generated=proto \
    --python_out=services/shard/src --grpc_python_out=services/shard/src \
    shard/generated/pmwallet/storage/v1/shard.proto
RUN mkdir -p services/node/src/node/grpc/generated services/miner/src/miner/grpc/generated \
    && uv run --locked --no-sync python -m grpc_tools.protoc -I proto \
    --python_betterproto2_out=services/node/src/node/grpc/generated \
    --python_betterproto2_opt=server_generation=async \
    proto/pmwallet/v1/node.proto proto/pmwallet/mining/v1/mining.proto
RUN uv run --locked --no-sync python -m grpc_tools.protoc -I proto \
    --python_betterproto2_out=services/miner/src/miner/grpc/generated \
    --python_betterproto2_opt=server_generation=async \
    proto/pmwallet/mining/v1/mining.proto

FROM build AS install-shard
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package shard

FROM build AS install-node
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package node

FROM build AS install-miner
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

FROM node:22-bookworm-slim AS build-demonstration-ui
WORKDIR /app/services/demonstration/frontend
COPY services/demonstration/frontend/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY services/demonstration/frontend/ ./
RUN npm run build

FROM runtime AS demonstration
COPY --from=install-node /opt/venv /opt/venv
COPY services/demonstration/*.py /app/services/demonstration/
COPY --from=build-demonstration-ui /app/services/demonstration/frontend/dist/ /app/services/demonstration/frontend/dist/
WORKDIR /app
ENV DEMO_HOST=0.0.0.0 DEMO_PORT=8787 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8787
CMD ["python", "-m", "services.demonstration"]

FROM runtime AS miner
COPY --from=install-miner /opt/venv /opt/venv
STOPSIGNAL SIGINT
CMD ["python", "-m", "miner"]
