# Настройка ноды

Из корня репозитория запусти ноду с тремя шардами и проверь HTTP.

```bash
docker compose up --build --wait node
curl -fsS http://127.0.0.1:8000/health
```

Чтобы переопределить настройки Compose, скопируй [`.env.node.example`](../.env.node.example) в `.env` и измени нужные значения. Адреса шардов заданы в секции `[allocation]` [конфигурации ноды](../services/node/config.toml). Новые сегменты по 1024 блока распределяются между шардами по кругу.

Нода хранит состояние в томе `node-state`, а шарды хранят тела блоков в томах `shard-data`, `shard-2-data` и `shard-3-data`. Тома сохраняются после `docker compose down`.

## Проверка gRPC без Rust-клиента

Подготовь [Python-окружение](development.md) и выполни из корня репозитория:

```bash
uv run --package node python - <<'PY'
import asyncio

import grpc
from node.grpc.generated.pmwallet.v1 import GetBalanceRequest, NodeServiceStub

async def main():
    async with grpc.aio.insecure_channel("127.0.0.1:5051") as channel:
        stub = NodeServiceStub(channel)
        async with asyncio.timeout(5):
            print(await stub.get_balance(GetBalanceRequest(address=bytes(32))))

asyncio.run(main())
PY
```

[Обмен между узлами](../services/node/README.md#обмен-между-узлами) · [Телеметрия](../services/node/README.md#телеметрия)
