# Разработка PM Wallet

Из корня репозитория установи Python и зависимости через [uv](https://docs.astral.sh/uv/).

```bash
uv python install 3.14
uv sync --locked --all-packages
```

Исходные схемы gRPC находятся в `proto/`. Для проверки схем и генерации Python-кода используй [Buf CLI](https://buf.build/docs/cli/).

```bash
buf lint
buf generate
```

Rust-клиент находится в `services/client/`. Типы gRPC генерируются при сборке Cargo.

```bash
cargo build --locked --manifest-path services/client/Cargo.toml
```

| Компонент | Исходники |
| --- | --- |
| Ядро блокчейна | `services/core/` |
| Нода и P2P | [`services/node/`](../services/node/README.md) |
| Майнер | [`services/miner/`](../services/miner/README.md) |
| gRPC-хранилище тел блоков | [`services/shard/`](../services/shard/) |
| Веб-панель | [`services/obs/`](../services/obs/README.md) |
