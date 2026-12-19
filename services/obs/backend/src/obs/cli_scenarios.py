"""Run the E2E demonstration through the compiled Rust wallet CLI."""

import asyncio
import hashlib
import json
import os
from pathlib import Path

from .network import check
from .scenarios import Scenarios


class CliScenarios(Scenarios):
    def __init__(self, emit):
        super().__init__(emit)
        default = Path(__file__).resolve().parents[4] / "client/target/debug/client"
        self.cli = Path(os.environ.get("PMWALLET_CLI", default))
        self.wallets = {name: self.root / f"{name}.key" for name in "ABC"}
        self.signed = {}
        self.password_file = self.root / "wallet-password"
        descriptor = os.open(self.password_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as password_file:
            password_file.write(os.urandom(24).hex())

    async def command(self, *args, nodes=(), succeeds=True):
        check(self.cli.is_file(), f"Rust CLI не найден: {self.cli}")
        command = [str(self.cli)]
        for node in nodes:
            command.extend(("--node", f"http://127.0.0.1:{self.nodes[node].grpc_port}"))
        command.extend(map(str, args))
        env = {**os.environ, "PMWALLET_PASSWORD_FILE": str(self.password_file)}
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
        )
        try:
            async with asyncio.timeout(15):
                stdout, stderr = await process.communicate()
        except BaseException:
            process.kill()
            await process.wait()
            raise
        output, error = stdout.decode().strip(), stderr.decode().strip()
        check((process.returncode == 0) == succeeds, f"CLI: {' '.join(command)}: {error}")
        return output, error

    async def setup(self, count=3):
        for name in "ABC":
            (address, _) = await self.command("create_wallet", self.wallets[name])
            public, _ = await self.command("--wallet", self.wallets[name], "get_public_key")
            check(
                hashlib.sha256(bytes.fromhex(public)).hexdigest() == address, "Адрес CLI не совпал"
            )
            self.addresses[name] = address
            self.public[name] = bytes.fromhex(public)
        self.genesis.write_text(json.dumps({self.addresses["A"]: 1000}))
        await super().setup(count)
        await self.event("W", "N1", "Rust CLI", "Кошельки A, B и C созданы Rust-клиентом", "ok")

    async def submit(self, n, label, drop=False):
        check(not drop, "Повторная отправка подписанного файла не теряет ответ")
        tx = self.tx[label]
        result, _ = await self.command("submit_signed", self.signed[label], nodes=(n,))
        check(result == tx.tx_id, f"Повторная отправка {label} изменила txId")
        await self.event(
            "W",
            n,
            "SubmitTransaction",
            f"{label}: Rust CLI повторил подписанный запрос",
            "ok",
            txId=result,
        )

    async def transfer(self, label, n, a, b, value, drop=False):
        target = self.nodes[n]
        signed = self.signed[label] = self.root / f"{label}.signed.pb"
        before = set(await target.store.pending_transaction_ids(0, 1000))
        nodes = (n, "N1") if label == "T3" else (n,)
        target.gateway.drop = drop
        if label == "T3":
            target.gateway.silent = True
        try:
            output, error = await self.command(
                "--wallet",
                self.wallets[a],
                "send",
                self.addresses[b],
                value,
                "--save-signed",
                signed,
                nodes=nodes,
                succeeds=not drop,
            )
        finally:
            target.gateway.silent = False
            target.gateway.drop = False
        if label == "T3":
            check(
                "timed out" in error and "127.0.0.1" in error, "CLI не переключился после таймаута"
            )
            await self.event("N3", "W", "Timeout", "Rust CLI: таймаут N3 через 2 с", "warn")
            await self.event("W", "N1", "Failover", "Клиент сам выбрал следующий --node", "ok")
        if drop:
            check("timed out" in error and signed.is_file(), "Не сохранён запрос до потери ответа")
            ids = set(await target.store.pending_transaction_ids(0, 1000)) - before
            check(len(ids) == 1, "Транзакция не принята до потери ответа")
            tx_id = ids.pop()
            await self.event(
                n,
                "W",
                "Deadline",
                "Ответ потерян; Rust CLI сохранил подписанный запрос",
                "warn",
                txId=tx_id,
            )
        else:
            tx_id = output
        recipient = self.nodes["N1" if label == "T3" else n]
        tx = await recipient.store.pending_transaction(tx_id)
        check(tx is not None, f"Транзакция {label} не появилась в мемпуле")
        self.tx[label] = tx
        await self.event(
            "W", n, "Rust CLI", f"{label}: {a} → {b} · {value} монет", "ok", txId=tx_id
        )

    async def delivery(self, loss=False):
        await self.partition("N3")
        await self.event("N3", "N1", "P2P", "N3 изолирован от майнеров", "warn")
        await self.transfer("T2", "N3", "B", "C", 30)
        for n in ("N1", "N2"):
            await self.status(n, "T2", "NOT_FOUND", 0)
        await self.mesh()
        await self.inventory("N1", "N3")
        await self.mine(times=3)
        await self.transfer("T3", "N3", "A", "C", 50)
        await self.mine(times=3)
        await self.audit((850, 70, 80), ["T1", "T2", "T3"])

    async def run(self, case):
        check(case == "cli", "Неизвестный сценарий Rust CLI")
        await self.setup()
        for title, action in (
            ("Первый перевод и повтор", self.first),
            ("Доставка и автоматическое переключение", self.delivery),
            ("Реорганизация", self.fork),
            ("Подключение нового узла", self.join),
        ):
            await self.event("N1", "N1", "Rust CLI E2E", title)
            await action()
