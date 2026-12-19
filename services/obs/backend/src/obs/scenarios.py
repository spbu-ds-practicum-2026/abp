import asyncio
import json
from dataclasses import replace
from threading import Event

from core.block import Block
from core.miner import Miner
from node.grpc.service import transaction_from_message, transaction_to_message

from .network import Network, check, mining, rpc


def sign(tx, key):
    signature = key.sign(tx.signing_bytes())
    return replace(tx, inputs=tuple(replace(i, signature=signature) for i in tx.inputs))


class Scenarios(Network):
    def __init__(self, emit):
        super().__init__()
        self.emit = emit
        self.fast = False

    async def event(self, src, dst, op, text, kind="info", **data):
        await self.emit(src, dst, op, text, kind, data)

    async def setup(self, count=3):
        for i in range(1, count + 1):
            await self.add(f"N{i}")
        await self.mesh()

    async def prepare(self, n, a, b, amount):
        client = self.nodes[n].client
        await self.event(
            "W", n, "PrepareTransaction", f"{a} → {b} · {amount} монет. Подобрать свободные UTXO"
        )
        msg = rpc.PrepareTransactionRequest(
            sender_public_key=self.public[a], recipient_address=self.addresses[b], amount=amount
        )
        async with asyncio.timeout(2):
            result = await client.prepare_transaction(msg)
        tx = transaction_from_message(result.unsigned_transaction)
        signed = sign(tx, self.keys[a])
        await self.event(
            n,
            "W",
            "Ed25519",
            f"Кошелёк {a} подписал входы · сдача {sum(o.amount for o in tx.outputs[1:])}",
            txId=signed.tx_id,
            transaction=json.loads(signed.to_bytes()),
        )
        return signed

    async def submit(self, n, label, drop=False):
        tx = self.tx[label]
        node = self.nodes[n]
        node.gateway.drop = drop
        await self.event(
            "W",
            n,
            "SubmitTransaction",
            f"{label} · проверка подписи, входов и суммы",
            txId=tx.tx_id,
        )
        try:
            async with asyncio.timeout(0.45 if drop else 4):
                result = await node.client.submit_transaction(
                    rpc.SubmitTransactionRequest(signed_transaction=transaction_to_message(tx))
                )
        except TimeoutError:
            check(
                drop and await node.store.pending_transaction(tx.tx_id),
                "Транзакция не принята до потери ответа",
            )
            await self.event(
                n,
                "W",
                "Deadline",
                f"{label} уже в мемпуле. Стенд прервал ответ клиенту",
                "warn",
                txId=tx.tx_id,
            )
            return
        check(not drop and result.tx_id == tx.tx_id, "Ответ SubmitTransaction не совпадает")
        await self.status(n, label, "PENDING", 0)
        await self.event(
            n, "W", "PENDING", f"{label} ожидает включения в блок", "ok", txId=result.tx_id
        )

    async def transfer(self, label, n, a, b, value, drop=False):
        self.tx[label] = await self.prepare(n, a, b, value)
        await self.submit(n, label, drop)

    async def status(self, n, label, expected, count):
        result = await self.nodes[n].client.get_transaction_status(
            rpc.GetTransactionStatusRequest(tx_id=self.tx[label].tx_id)
        )
        check(
            result.status == getattr(rpc.TransactionStatus, expected)
            and result.confirmations == count,
            f"{n} · {label} · ожидалось {expected} × {count}, получено {result}",
        )

    async def inventory(self, dst, src):
        link = self.links[dst, src]
        ids = (await link.request(type="inventory", offset=0))["ids"]
        await self.event(src, dst, "inventory", f"Обмен мемпулами · {len(ids)} txId", ids=ids)
        for key in ids:
            await self.event(dst, src, "transaction", "Запрос тела по txId", txId=key)
            async with link.lock:
                await self.nodes[dst].peer._sync_transaction(link.reader, link.writer, key)
            check(await self.nodes[dst].store.pending_transaction(key), "Транзакция не доставлена")
            await self.event(
                src, dst, "Mempool", "Подпись проверена, перевод добавлен в мемпул", "ok", txId=key
            )

    async def build(self, n, txs=None, miner=None, parent=None):
        store = self.nodes[n].store
        return await Miner().mine_next_block(
            parent or await store.get_tip_block(),
            await store.mining_transactions() if txs is None else txs,
            self.addresses[miner or "M" + n[1]],
        )

    async def mine(self, n="N1", times=1, *, timestamp: int | None = None):
        node = self.nodes[n]
        for _ in range(times):
            store = node.store
            m = "M" + n[1]
            async with asyncio.timeout(10):
                template = await node.mining.get_block_template(
                    mining.GetBlockTemplateRequest(miner_address=self.addresses[m])
                )
            block = Block.from_bytes(template.block)
            if timestamp is not None:
                block.header.timestamp = timestamp
                if block.header.version == 2:
                    parent = await store.get_tip_header()
                    block.header.elapsed = parent.next_elapsed(timestamp)
            await self.event(
                n,
                m,
                "GetBlockTemplate",
                f"Шаблон получен по gRPC · поиск nonce для блока #{block.header.height}",
                parent=block.header.prev_hash,
                difficulty=block.header.difficulty_bits,
            )
            stop = Event()
            try:
                await asyncio.to_thread(Miner().mine, block, stop)
            finally:
                stop.set()
            await self.event(
                m,
                n,
                "SubmitBlock",
                f"Найден nonce {block.header.nonce} · проверка кандидата",
                block=json.loads(block.to_bytes()),
                hash=block.block_hash.hex(),
            )
            async with asyncio.timeout(10):
                result = await node.mining.submit_mined_block(
                    mining.SubmitMinedBlockRequest(block=block.to_bytes())
                )
                check(result.canonical, "Кандидат отклонён")
            check(
                (await store.get_tip_header()).block_hash == block.block_hash,
                "Неверный шаг майнинга",
            )
            await self.committed(n, block)
            for dst, src in self.links:
                if src == n:
                    await self.sync(dst, src)
        return block

    async def committed(self, n, block):
        h = block.header.height
        digest = block.block_hash.hex()
        row = next(
            r
            for r in self.nodes[n].snapshot(self.addresses, self.tx)["blocks"]
            if r["hash"] == digest
        )
        for label, tx in self.tx.items():
            if tx.tx_id in row["tx"] and row["main"]:
                await self.event(
                    n,
                    n,
                    "CONFIRMED",
                    f"{label} включена в блок #{h} · первое подтверждение",
                    "ok",
                    txId=tx.tx_id,
                )
            if row["main"] and h >= 3:
                status, count = await self.nodes[n].store.get_transaction_status(tx.tx_id)
                if count == 3 and status.name == "FINALIZED":
                    await self.event(
                        n, n, "FINALIZED", f"{label} · три подтверждения", "ok", txId=tx.tx_id
                    )
        await self.event(
            n,
            n + row["shard"],
            "PutBlock",
            f"#{h} · сегмент {row['segment']} · "
            + ("вершина зафиксирована" if row["main"] else "боковая ветвь сохранена"),
            "ok",
            **row,
        )

    async def sync(self, dst, src):
        link = self.links[dst, src]
        store = self.nodes[dst].store
        before = await store.get_tip_header()
        top = (await self.nodes[src].store.get_tip_header()).height
        heights = list(range(before.height, -1, -1))
        hashes = (await link.request(type="hashes", heights=heights))["hashes"]
        local = await store.canonical_hashes_at(heights)
        common = next(h for h in heights if hashes.get(str(h)) == local[h].hex())
        if common < before.height:
            await self.event(
                dst,
                src,
                "hashes",
                f"Расхождение после #{common} · сравниваем накопленную работу ветвей",
                "warn",
                hashes=hashes,
            )
        for h in range(common + 1, top + 1):
            payload = (await link.request(type="block", height=h))["block"]
            block = Block.from_bytes(json.dumps(payload).encode())
            check(block.header.height == h, "Неверная высота ответа")
            await self.event(
                src,
                dst,
                "block",
                f"Блок #{h} · проверка родителя, PoW и UTXO",
                hash=block.block_hash.hex(),
                block=payload,
            )
            changed = await store.accept_peer_block(block)
            if changed and common < before.height:
                await self.event(
                    dst,
                    dst,
                    "Reorg",
                    f"Откат {before.height - common} блоков и их наград · новая вершина #{h}",
                    "warn",
                    previous=before.block_hash.hex(),
                    tip=block.block_hash.hex(),
                )
            await self.committed(dst, block)

    async def audit(self, balances, labels):
        ref = None
        for n, node in self.nodes.items():
            state = node.snapshot(self.addresses, self.tx)
            for a, v in zip("ABC", balances, strict=True):
                response = await node.client.get_balance(
                    rpc.GetBalanceRequest(address=bytes.fromhex(self.addresses[a]))
                )
                check(
                    response.balance == v and response.block_height == state["height"],
                    f"{n} · баланс {a} ≠ {v}",
                )
            for label in labels:
                row = state["tx"][label]
                check(len(row["hits"]) == 1, f"{n} · {label} не уникальна")
                await self.status(n, label, "FINALIZED", state["height"] - row["hits"][0] + 1)
            check(
                state["genesis"] == 1000 and state["total"] == 1000 + state["rewards"],
                "Нарушена эмиссия",
            )
            check(
                all(r["shard"] == "AB"[r["h"] // 2 % 2] for r in state["blocks"]), "Неверный шард"
            )
            fingerprint = (state["hash"], state["outputs"], state["index"])
            check(ref is None or ref == fingerprint, "Расхождение вершин, UTXO или индекса")
            ref = fingerprint
        await self.event(
            "N1",
            "W",
            "GetBalance",
            f"Сверены {len(self.nodes)} узла · A {balances[0]} · B {balances[1]} · C {balances[2]}",
            "ok",
            balances=state["balances"],
            tip=state["hash"],
        )

    async def first(self):
        await self.audit((1000, 0, 0), [])
        await self.transfer("T1", "N1", "A", "B", 100, True)
        for n in ("N1", "N2"):
            await self.submit(n, "T1")
        await self.mine()
        await self.status("N1", "T1", "CONFIRMED", 1)
        await self.mine(times=2)
        await self.audit((900, 100, 0), ["T1"])

    async def delivery(self, loss=False):
        if loss:
            link = self.links["N1", "N3"]
            await self.inventory("N1", "N3")
            deadline = asyncio.get_running_loop().time() + 30
        else:
            await self.partition("N3")
            await self.event(
                "N3", "N1", "P2P", "N3 изолирован от обоих майнеров · gRPC доступен", "warn"
            )
        await self.transfer("T2", "N3", "B", "C", 30)
        for n in ("N1", "N2"):
            await self.status(n, "T2", "NOT_FOUND", 0)
        if loss:
            await self.event(
                "N3",
                "N1",
                "inventory",
                "Первичная доставка пропущена · следующий опрос через 30 с",
                "warn",
            )
            await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
            check(link is self.links["N1", "N3"], "Смена соединения")
        else:
            await self.mesh()
            await self.event("N1", "N3", "hello", "Связь восстановлена · genesis совпадает")
        await self.inventory("N1", "N3")
        await self.mine(times=3)
        if loss:
            return await self.audit((900, 70, 30), ["T1", "T2"])
        self.nodes["N3"].gateway.silent = True
        try:
            await self.prepare("N3", "A", "C", 50)
        except TimeoutError:
            await self.event(
                "N3", "W", "Timeout", "Нет ответа 2 с · клиент переключается на N1", "warn"
            )
        else:
            raise AssertionError("Ожидался таймаут N3")
        finally:
            self.nodes["N3"].gateway.silent = False
        await self.transfer("T3", "N1", "A", "C", 50)
        await self.mine(times=3)
        await self.audit((850, 70, 80), ["T1", "T2", "T3"])

    async def fork(self):
        if (await self.nodes["N1"].store.get_tip_header()).height % 2:
            await self.mine()
        # Give both branches the same block timestamps, independent of presentation pauses.
        timestamp = (await self.nodes["N1"].store.get_tip_header()).timestamp
        await self.partition("N1")
        check(set(self.links) == {("N2", "N3"), ("N3", "N2")}, "Ошибка изоляции")
        await self.event("N1", "N2", "Partition", "N1 изолирован · N2 и N3 остаются вместе", "warn")
        await self.transfer("T4", "N1", "A", "B", 40)
        await self.transfer("X", "N2", "A", "C", 40)
        for label in ("T4", "X"):
            i = self.tx[label].inputs[0]
            check(
                (i.previous_tx_id, i.output_index) == (self.tx["T3"].tx_id, 1), "Ожидалась сдача T3"
            )
        await self.mine("N2", 3, timestamp=timestamp)
        winner = await self.mine("N1", 4, timestamp=timestamp)
        await self.status("N2", "X", "FINALIZED", 3)
        await self.mesh()
        await self.event("N1", "N2", "hello", "Связь восстановлена · сравнение работы ветвей +4 и +3")
        for dst in ("N2", "N3"):
            await self.sync(dst, "N1")
            state = self.nodes[dst].snapshot(self.addresses, self.tx)
            check(
                state["hash"] == winner.block_hash.hex()
                and state["balances"]["M2"] == 0
                and not state["tx"]["X"]["hits"],
                "Ошибка отката X",
            )
            await self.status(dst, "X", "REJECTED", 0)
            await self.event(
                dst,
                dst,
                "REJECTED",
                "X отклонена · выход уже потрачен в T4. Три награды M2 исключены",
                "warn",
                txId=self.tx["X"].tx_id,
            )
            await self.status(dst, "T4", "FINALIZED", 4)
        await self.audit((810, 110, 80), ["T1", "T2", "T3", "T4"])

    async def join(self):
        await self.transfer("T5", "N1", "C", "B", 20)
        await self.mine(times=3)
        await self.add("N4")
        hello = await self.connect("N4", "N1")
        await self.event(
            "N4", "N1", "hello", "N4 начинает с genesis · запрашивает цепочку", hello=hello
        )
        await self.sync("N4", "N1")
        await self.audit((810, 130, 60), ["T1", "T2", "T3", "T4", "T5"])

    async def node_membership(self):
        await self.setup()
        await self.transfer("T1", "N1", "A", "B", 100)
        await self.mine(times=3)
        await self.audit((900, 100, 0), ["T1"])
        await self.partition("N3")
        await self.event("N3", "N1", "Partition", "N3 отключён от P2P-сети; его локальная цепочка сохранена", "warn")
        await self.mine(times=2)
        check((await self.nodes["N3"].store.get_tip_header()).height == 3, "Изолированный N3 неожиданно обновился")
        await self.event("N1", "N1", "ScenarioResult", "Сеть продолжила работу без N3: высота N1 и N2 — 5, N3 — 3", "ok")
        await self.add("N4")
        await self.event("N4", "N4", "NodeJoin", "Новый N4 запущен с genesis; теперь подключим его к сети")
        await self.connect("N4", "N1")
        await self.event("N4", "N1", "hello", "N4 подключён к N1 и запрашивает историю")
        await self.sync("N4", "N1")
        await self.mesh()
        await self.event("N3", "N1", "hello", "N3 снова подключён; синхронизируем пропущенные блоки")
        await self.sync("N3", "N1")
        await self.audit((900, 100, 0), ["T1"])
        await self.event("N1", "N1", "ScenarioResult", "Четыре ноды сошлись: вершина, UTXO, индекс и эмиссия проверены", "ok")

    async def run(self, case):
        if case == "nodes":
            return await self.node_membership()
        if case.startswith("i"):
            from .integration import CASES

            return await CASES[case](self)
        await self.setup()
        for i, fn in enumerate((self.first, self.delivery, self.fork, self.join), 1):
            self.fast = case != "all" and i < int(case[0])
            await self.event(
                "N1",
                "N1",
                f"E2E · 0{i}",
                ("Подготовка · " if self.fast else "")
                + ("Первый перевод", "Доставка и отказ", "Реорганизация", "Новый узел")[i - 1],
            )
            if case == "2b" and i == 2:
                return await self.delivery(True)
            await fn()
            if case == str(i):
                break
