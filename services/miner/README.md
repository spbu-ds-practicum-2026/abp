# Miner

Майнер работает отдельным процессом в составе узла. Он подключается к внутреннему gRPC MiningService ноды, получает шаблон блока, подбирает nonce и отправляет найденный блок обратно. При смене вершины майнер прекращает старый поиск. Мемпул, валидатор и хранилище принадлежат ноде.

## Docker Compose

Профиль `mining` включает майнер при запуске узла. Укажи адрес своего кошелька — SHA-256 публичного ключа, 64 символа нижнего hex-регистра:

```bash
MINER_ADDRESS=abababababababababababababababababababababababababababababababab docker compose --profile mining up --build --wait
```

Замени адрес из примера своим. Контейнер подключается к `node:5052` через DNS Compose; фиксированный IP не нужен.
Подробности P2P-настройки и проверка — в [README ноды](../node/README.md#обмен-между-узлами).

## Через uv

В разных терминалах запусти ноду и майнер:

```bash
uv run --package node python -m node
MINER_ADDRESS=abababababababababababababababababababababababababababababababab uv run --package miner python -m miner
```

`NODE_ENDPOINT` задаёт адрес внутреннего API ноды (по умолчанию `127.0.0.1:5052`).
