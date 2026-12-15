# Node

## Docker Compose

Из корня репозитория запусти ноду и проверь HTTP.

```bash
docker compose up --build --wait
curl -fsS http://127.0.0.1:8000/health
```

gRPC API ноды доступен на `127.0.0.1:5051`. Нода обращается к отдельному сервису `shard:5101` по внутренней сети Compose. Адрес задаётся в [карте размещения](allocation.compose.json).

Нода хранит `/data/database.db` в томе `node-state`, шард хранит `/data/blocks.db` в томе `shard-data`. Оба тома сохраняются после `docker compose down`. При переходе со старого Compose с локальным шардом данные остаются в прежнем томе `node-data`. Новый стенд создаёт отдельные тома и начинает с genesis, поскольку в старой карте размещения сохранён адрес `127.0.0.1:5101`.

## Запуск через uv

```bash
uv run --package node python -m node
```

Остановить сервер: `Ctrl+C`.

Сервис одновременно поднимает:

- HTTP healthcheck через FastAPI/Uvicorn: `http://127.0.0.1:8000/health`;
- gRPC NodeService для клиентов: `127.0.0.1:5051`;
- внутренний gRPC MiningService: `127.0.0.1:5052` (в Compose доступен майнеру как `node:5052`).

По умолчанию узел запускает локальный gRPC-шард на `127.0.0.1:5101`. Состояние хранится в `database.db`, тела блоков — в `database-shard.db`.

Через переменные окружения можно задать `HTTP_HOST`, `HTTP_PORT`, `GRPC_HOST`, `GRPC_PORT`, `DATABASE_PATH` и `LOCAL_SHARD_PORT`. Для внешних шардов на первом запуске передай `ALLOCATION_FILE` с [картой размещения](allocation.compose.json). При восстановлении уже настроенной базы без файла распределения используй `LOCAL_SHARD_PORT=0`.

Для тестовых переводов укажи при первом запуске `GENESIS_FILE` с JSON-объектом вида `{"<hex-адрес>": 100}`. `GENESIS_DIFFICULTY_BITS` задаёт сложность, по умолчанию 20. Без файла genesis создаётся с пустым набором начальных UTXO.

## Майнинг

Майнер — отдельный компонент узла. Нода выдаёт ему шаблон блока из текущего мемпула, сообщает о смене вершины и проверяет найденный блок по общим правилам консенсуса. Внутренний порт задаётся через `MINING_HOST` и `MINING_PORT` (по умолчанию `127.0.0.1:5052`); в Compose порт открыт только внутри сети сервисов. Профиль `mining` включает майнер при запуске узла. Инструкция — в [README майнера](../miner/README.md).

Для внутреннего gRPC-соединения нода ограничивает одну транзакцию в мемпуле 3 МиБ, а шаблон блока — размером чуть меньше 4 МиБ. Если все 100 ожидающих транзакций не помещаются, майнер получает их первый подходящий префикс; остальные остаются для следующих блоков. Это ограничение передачи шаблона, а не новое правило консенсуса.

## Проверить

```bash
uv run --package node python - <<'PY'
import grpc
from node.grpc.generated.pmwallet.v1 import *

channel = grpc.insecure_channel("127.0.0.1:5051")
grpc.channel_ready_future(channel).result(timeout=5)
stub = NodeServiceStub(channel)

print(stub.get_balance(GetBalanceRequest(address=bytes(32))))
channel.close()
PY
```

Тесты ядра и ноды из корня репозитория.

```bash
uv run --package core python -m unittest discover -s services/core/tests
uv run --package node python -m unittest discover -s services/node/tests
uv run --all-packages python -m unittest discover -s services/miner/tests
```
