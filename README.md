# ABP

## Структура

- `proto/` — исходные `.proto`-файлы;
- `services/node/` — Python Node-сервис;
- `services/miner/` — процесс майнинга в составе узла;
- `services/shard/` — gRPC-сервис хранения тел блоков;
- `services/client/` — Rust-клиент;
- [Demonstration](services/demonstration/README.md#docker-и-публичный-домен) — стенд и мониторинг нод по HTTPS в Docker;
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

Для запуска [сайта и двух нод P2P](services/demonstration/README.md) выполните `.venv/bin/python -m services.demonstration.live` и откройте [мониторинг сети](http://127.0.0.1:8788/#nodes).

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
