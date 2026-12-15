FROM ghcr.io/astral-sh/uv:0.13.12 AS uv
FROM python:3.14-slim-trixie AS build-base

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /build

FROM build-base AS build-core
COPY services/core/pyproject.toml core/pyproject.toml
COPY services/core/src core/src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /dist core

FROM build-base AS generate-base
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system 'betterproto2-compiler==0.10.1' 'grpcio-tools==1.85.3'

FROM generate-base AS build-shard
COPY services/shard/pyproject.toml shard/pyproject.toml
COPY services/shard/src shard/src
COPY proto/pmwallet/storage/v1/shard.proto proto/pmwallet/storage/v1/shard.proto
RUN python -m grpc_tools.protoc -I shard/generated=proto \
    --python_out=shard/src --grpc_python_out=shard/src \
    shard/generated/pmwallet/storage/v1/shard.proto
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /dist shard

FROM generate-base AS build-node
COPY services/node/pyproject.toml node/pyproject.toml
COPY services/node/src node/src
COPY proto/pmwallet/v1/node.proto proto/pmwallet/v1/node.proto
COPY proto/pmwallet/mining/v1/mining.proto proto/pmwallet/mining/v1/mining.proto
RUN generated=node/src/node/grpc/generated \
    && mkdir -p "$generated" \
    && python -m grpc_tools.protoc -I proto \
        --python_betterproto2_out="$generated" --python_betterproto2_opt=server_generation=async \
        proto/pmwallet/v1/node.proto proto/pmwallet/mining/v1/mining.proto
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /dist node

FROM generate-base AS build-miner
COPY services/miner/pyproject.toml miner/pyproject.toml
COPY services/miner/src miner/src
COPY proto/pmwallet/mining/v1/mining.proto proto/pmwallet/mining/v1/mining.proto
RUN generated=miner/src/miner/grpc/generated \
    && mkdir -p "$generated" \
    && python -m grpc_tools.protoc -I proto \
        --python_betterproto2_out="$generated" --python_betterproto2_opt=server_generation=async \
        proto/pmwallet/mining/v1/mining.proto
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /dist miner

FROM build-base AS install-shard
RUN uv venv /opt/venv
COPY --from=build-shard /dist/ /wheels/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python /wheels/*.whl

FROM build-base AS install-node
RUN uv venv /opt/venv
COPY --from=build-core /dist/ /wheels/
COPY --from=build-shard /dist/ /wheels/
COPY --from=build-node /dist/ /wheels/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python /wheels/*.whl

FROM build-base AS install-miner
RUN uv venv /opt/venv
COPY --from=build-core /dist/ /wheels/
COPY --from=build-miner /dist/ /wheels/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python /wheels/*.whl

FROM python:3.14-slim-trixie AS runtime

ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
WORKDIR /data

FROM runtime AS shard
COPY --from=install-shard /opt/venv /opt/venv
STOPSIGNAL SIGINT
EXPOSE 5101
CMD ["python", "-m", "shard", "--host", "0.0.0.0", "--port", "5101", "--database", "/data/blocks.db"]

FROM runtime AS node
COPY --from=install-node /opt/venv /opt/venv
ENV DATABASE_PATH=/data/database.db
EXPOSE 8000 5051 5052
CMD ["python", "-m", "node"]

FROM runtime AS miner
COPY --from=install-miner /opt/venv /opt/venv
STOPSIGNAL SIGINT
CMD ["python", "-m", "miner"]
