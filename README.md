# ABP

## Структура

- `proto/` — исходные `.proto`-файлы;
- `services/node/` — Python Node-сервис;
- `services/miner/` — процесс майнинга в составе узла;
- `services/shard/` — gRPC-сервис хранения тел блоков;
- `services/client/` — Rust-клиент;
- `services/core/` — Python Core-сервис;
- `docs/` — техническая документация.

## Предварительные требования

- [`uv`](https://docs.astral.sh/uv/) — установка Python, окружения и зависимостей;
- [`Buf CLI`](https://buf.build/docs/cli/) — lint и генерация `.proto`-файлов.

## Установка

```bash
uv python install 3.14
uv sync --locked --all-packages
```

## Сервисы

- [`Node`](services/node/README.md) — Python gRPC-сервис;
- [`Miner`](services/miner/README.md) — отдельный сервис Proof of Work;
- `Client` — Rust-клиент;
- `Core` — Python Core-сервис.

Корневой `compose.yaml` запускает ноду и шард отдельными сервисами с собственными томами SQLite.

```bash
docker compose up --build --wait
```

## Buf

Из корня репозитория:

```bash
buf lint
buf generate # for python
```

Rust-типы клиента генерируются при Cargo build
