"""Observations and an operator-confirmed test transfer on the connected PMWallet network."""

import asyncio
import logging
from typing import Annotated, Literal
from uuid import uuid4

import grpc
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .checks import operator
from .network import rpc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/checks/scenarios")

CATALOG = {
    "1": (
        "1. Первый перевод и повтор",
        "Дважды запрашивает статус TxID и сверяет однократное включение перевода в канонический блок.",
        "e2e",
    ),
    "2": (
        "2. Доставка и отказ узла",
        "Запрашивает TxID через все локальные gRPC-узлы и проверяет доставку перевода между нодами.",
        "e2e",
    ),
    "2b": (
        "2б. Потеря первой доставки",
        "Повторяет опрос статуса до 35 секунд, чтобы подтвердить доставку при периодическом обмене мемпулами.",
        "e2e",
    ),
    "3": (
        "3. Форк и реорганизация",
        "Проверяет историю вершин на смену канонической ветви и сверяет консенсус нод.",
        "e2e",
    ),
    "4": (
        "4. Подключение нового узла",
        "Сверяет вершины подключённых P2P-пиров и локальных нод на совпадение цепочки.",
        "e2e",
    ),
    "nodes": (
        "Добавление и отключение нод",
        "Проверяет состав подключённых локальных и внешних нод, общий genesis, синхронизацию вершин, балансы и шарды.",
        "e2e",
    ),
    "all": (
        "Сквозной прогон 1–4",
        "Последовательно запускает сценарии с первого по четвёртый. Повтор доставки запускается отдельно.",
        "e2e",
    ),
    "i1": (
        "1. Валидация данных",
        "Читает последние блоки каждой ноды с шардов и проверяет их хеши, Proof of Work и разбор тела.",
        "integration",
    ),
    "i2": (
        "2. Равные ветви",
        "Ищет конкурирующие вершины равной высоты в наблюдениях и сверяет текущие цепочки на общем уровне.",
        "integration",
    ),
    "i3": (
        "3. Сбой до фиксации",
        "Сверяет канонический индекс с телами на шардах и проверяет отсутствие незавершённых записей.",
        "integration",
    ),
    "i4": (
        "4. Недостающий родитель",
        "Проверяет связность prev_hash последних блоков относительно канонического индекса.",
        "integration",
    ),
    "i5": (
        "5. Недоступный шард",
        "Читает текущую вершину каждой ноды с её шарда и проверяет доступность и хеш ответа.",
        "integration",
    ),
    "demo": (
        "Сквозной показ перевода",
        "После подтверждения отправляет тестовый перевод и ждёт его доставки, блока и чтения с шардов.",
        "demo",
    ),
}
TX_CASES = {"1", "2", "2b", "all"}
SEEN = {"PENDING", "CONFIRMED", "FINALIZED"}
DEMO_STEPS = (
    ("send", "Приём в мемпул"),
    ("delivery", "Доставка второй ноде"),
    ("block", "Включение в общий блок"),
    ("storage", "Чтение с шардов"),
)
Case = Literal["1", "2", "2b", "3", "4", "nodes", "i1", "i2", "i3", "i4", "i5", "all"]
TxID = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Launch(BaseModel):
    case: Case
    tx: TxID | None = None


def result(status, message, **data):
    return {"status": status, "message": message, "data": data}


class LiveScenarios:
    def __init__(self, checks):
        self.live = checks.live
        self.checks = checks
        self.task = None
        self.version = 0
        self.generation = uuid4().hex
        self.run = {"case": None, "status": "ready", "results": [], "tx": None}

    def snapshot(self):
        return {
            **self.run,
            "version": self.version,
            "generation": self.generation,
            "catalog": [
                {
                    "id": key,
                    "title": title,
                    "description": text,
                    "group": group,
                    "uses_tx": key in TX_CASES,
                    "requires_confirmation": key == "demo",
                }
                for key, (title, text, group) in CATALOG.items()
            ],
        }

    def start(self, case, tx):
        if self.task and not self.task.done():
            raise HTTPException(409, "Проверка живой сети уже выполняется")
        if not self.live.nodes:
            raise HTTPException(409, "Сначала запустите локальные ноды")
        if case == "demo" and (len(self.live.nodes) < 2 or not self.checks.key or not tx):
            raise HTTPException(409, "Для показа нужны две ноды и настроенный кошелёк с переводом")
        self.run = {
            "case": case,
            "status": "running",
            "results": [],
            "tx": tx or self.checks.last_tx,
            "active_case": None,
            "actors": [],
            "broadcasting": case == "demo",
        }
        if case == "demo":
            self.run["steps"] = [
                {"id": key, "label": label, "status": "active" if key == "send" else "waiting"}
                for key, label in DEMO_STEPS
            ]
            self.run["message"] = "Отправляем подтверждённый оператором перевод"
        else:
            self.run["steps"] = []
            self.run["message"] = ""
        self.publish()
        self.task = asyncio.create_task(self.execute())
        return self.snapshot()

    async def stop(self, *, force=False):
        task = self.task
        if task and not task.done():
            if not force and self.run.get("broadcasting"):
                raise HTTPException(409, "Дождитесь ответа на отправку перевода")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self.task is task and self.run["status"] == "running":
                self.run["status"] = "stopped"
                self.publish()
        return self.snapshot()

    def publish(self):
        self.version += 1
        self.live.publish(
            {
                "scenario": {
                    **self.run,
                    "version": self.version,
                    "generation": self.generation,
                    "results": list(self.run["results"]),
                }
            }
        )

    async def execute(self):
        probes = {
            "1": self.transfer,
            "2": self.delivery,
            "2b": self.retry_delivery,
            "3": self.reorg,
            "4": self.peers,
            "nodes": self.node_membership,
            "i1": self.validate,
            "i2": self.equal,
            "i3": self.index,
            "i4": self.parents,
            "i5": self.shards,
        }
        try:
            if self.run["case"] == "demo":
                probes = {"demo": self.demonstration}
            cases = ("1", "2", "3", "4") if self.run["case"] == "all" else (self.run["case"],)
            for case in cases:
                self.run["active_case"] = case
                self.publish()
                try:
                    async with asyncio.timeout({"demo": 125, "2b": 42}.get(case, 8)):
                        outcome = await probes[case]()
                except (TimeoutError, grpc.aio.AioRpcError, LookupError) as error:
                    outcome = result(
                        "failed" if case == "i5" else "inconclusive",
                        "Истекло время ожидания. " + self.run["message"]
                        if case == "demo"
                        else "Нода или шард не ответили на проверку",
                        error=str(error),
                    )
                except ValueError as error:
                    outcome = result("failed", str(error))
                self.run["results"].append({"case": case, **outcome})
                self.live.emit(
                    "",
                    "",
                    "ScenarioResult",
                    self.run["tx"] if case in TX_CASES or case == "demo" else None,
                    title=CATALOG[case][0],
                    message=outcome["message"],
                    tone={"passed": "ok", "inconclusive": "warn", "failed": "error"}[
                        outcome["status"]
                    ],
                    data=outcome["data"],
                )
                self.publish()
            statuses = {row["status"] for row in self.run["results"]}
            self.run["status"] = next(
                status for status in ("failed", "inconclusive", "passed") if status in statuses
            )
            if self.run["case"] == "demo":
                self.run["message"] = outcome["message"]
        except asyncio.CancelledError:
            self.run["status"] = "stopped"
            raise
        except Exception:
            log.exception("Live scenario failed")
            self.run["status"] = "failed"
            self.run["message"] = (
                "Внутренняя ошибка проверки сети. Подробности записаны в журнал сервера"
            )
        finally:
            self.run["broadcasting"] = False
            self.publish()

    async def statuses(self, *, show_probe=True):
        tx = self.run["tx"]
        async with self.live.lock:

            async def query(i, client):
                address = self.live.address(i)
                if show_probe:
                    self.live.emit("client:wallet", address, "ScenarioProbe", tx)
                try:
                    async with asyncio.timeout(4):
                        response = await client.get_transaction_status(
                            rpc.GetTransactionStatusRequest(tx_id=tx)
                        )
                    return {"status": response.status.name, "confirmations": response.confirmations}
                except TimeoutError, grpc.aio.AioRpcError:
                    return {"status": "UNAVAILABLE", "confirmations": 0}

            peers = list(self.live.clients.items())
            responses = await asyncio.gather(*(query(i, client) for i, client in peers))
            return dict(zip((i for i, _ in peers), responses, strict=True))

    def demo_step(self, active, message, *, done=None, actors=()):
        self.run["steps"] = [
            {
                **step,
                "status": "done"
                if step["id"] == done
                else "active"
                if step["id"] == active
                else step["status"],
            }
            for step in self.run["steps"]
        ]
        self.run.update(message=message, actors=list(actors))
        self.publish()

    async def demonstration(self):
        tx = self.run["tx"]
        try:
            await self.checks.transfer(tx)
        except HTTPException as error:
            self.run["broadcasting"] = False
            if error.status_code != 503:
                return result("failed", error.detail)
            self.demo_step("send", "Ответ на отправку потерян. Сверяем статус по TxID")
        else:
            self.run["broadcasting"] = False
            self.demo_step(
                "delivery",
                "Нода 1 приняла перевод. Ждём вторую ноду",
                done="send",
                actors=("client:wallet", self.live.address(1)),
            )
        while True:
            rows = await self.statuses(show_probe=False)
            if any(row["status"] == "REJECTED" for row in rows.values()):
                return result("failed", "Нода отклонила перевод", nodes=rows)
            if self.run["steps"][0]["status"] == "active" and rows.get(1, {}).get("status") in SEEN:
                self.demo_step(
                    "delivery",
                    "Нода 1 видит перевод. Ждём вторую ноду",
                    done="send",
                    actors=("client:wallet", self.live.address(1)),
                )
            if (
                self.run["steps"][1]["status"] == "active"
                and self.status_result(rows)["status"] == "passed"
            ):
                peer = self.live.address(2)
                self.live.emit(
                    peer,
                    "client:wallet",
                    "DemoDelivery",
                    tx,
                    message="Вторая нода подтвердила получение перевода по gRPC",
                )
                self.demo_step(
                    "block",
                    "Обе ноды видят перевод. Ждём включения в общий блок",
                    done="delivery",
                    actors=(self.live.address(1), peer),
                )
            if (
                self.run["steps"][2]["status"] in {"active", "done"}
                and len(rows) == 2
                and all(row["confirmations"] > 0 for row in rows.values())
            ):
                evidence = await self.demo_block(tx)
                if evidence:
                    self.demo_step(
                        None,
                        "Перевод найден в одном каноническом блоке на обеих нодах",
                        done="storage",
                        actors=("shard:1", "shard:2"),
                    )
                    return result("passed", self.run["message"], **evidence)
            await asyncio.sleep(1)

    async def demo_block(self, tx):
        async with self.live.lock:
            if len(self.live.nodes) != 2:
                return None
            hits = []
            for store, _ in self.live.nodes.values():
                summary = await store.canonical_summary()
                _, count = await store.get_transaction_status(tx)
                if count <= 0:
                    return None
                height = summary[1] - count + 1
                digest = (await store.canonical_hashes_at([height])).get(height)
                if digest is None:
                    return None
                hits.append((store, summary, height, digest))
            if hits[0][2:] != hits[1][2:]:
                return None
            height, digest = hits[0][2:]
            if self.run["steps"][2]["status"] != "done":
                actors = tuple(self.live.address(i) for i in self.live.nodes)
                self.live.emit(
                    actors[0],
                    actors[0],
                    "DemoBlock",
                    tx,
                    height=height,
                    message="Обе ноды указывают на один канонический блок",
                )
                self.demo_step(
                    "storage",
                    f"Общий блок #{height}. Читаем тела с обоих шардов",
                    done="block",
                    actors=actors,
                )
            for store, summary, height, digest in hits:
                block = await store.read_block(digest)
                if await store.canonical_summary() != summary:
                    return None
                if (
                    block is None
                    or block.block_hash != digest
                    or not block.has_valid_proof()
                    or sum(item.tx_id == tx for item in block.transactions) != 1
                ):
                    raise ValueError(
                        "Шард не вернул ожидаемый блок с единственным вхождением перевода"
                    )
            return {"height": height, "hash": digest.hex(), "tx": tx}

    def status_result(self, rows, **data):
        if len(rows) < 2:
            message = "Для проверки доставки нужны две локальные ноды"
        elif all(row["status"] in SEEN for row in rows.values()):
            return result("passed", "Обе локальные ноды видят перевод", nodes=rows, **data)
        elif any(row["status"] == "REJECTED" for row in rows.values()):
            return result("failed", "Нода отметила перевод как отклонённый", nodes=rows, **data)
        else:
            message = "Доставка на обе ноды пока не подтверждена"
        return result("inconclusive", message, nodes=rows, **data)

    async def transfer(self):
        if not (tx := self.run["tx"]):
            return result("inconclusive", "Укажите TxID или сначала отправьте тестовый перевод")
        first = await self.statuses()
        repeated = await self.statuses()
        confirmed = [
            (i, row["confirmations"])
            for i, row in repeated.items()
            if row["confirmations"] > 0 and first.get(i) == row
        ]
        if not confirmed:
            return result(
                "inconclusive",
                "Подтверждённое включение пока не наблюдается",
                first=first,
                repeated=repeated,
            )
        found = {}
        async with self.live.lock:
            for i, count in confirmed:
                if i not in self.live.nodes:
                    continue
                store, _ = self.live.nodes[i]
                status, current_count = await store.get_transaction_status(tx)
                if current_count != count or status.name != repeated[i]["status"]:
                    continue
                summary = await store.canonical_summary()
                height = summary[1] - count + 1
                hashes = await store.canonical_hashes_at([height])
                block = await store.read_block(hashes[height]) if height in hashes else None
                if await store.canonical_summary() != summary or await store.get_transaction_status(
                    tx
                ) != (status, count):
                    continue
                if block is None or sum(item.tx_id == tx for item in block.transactions) != 1:
                    return result(
                        "failed", "Индекс перевода расходится с телом блока", node=i, height=height
                    )
                found[i] = height
        if not found:
            return result(
                "inconclusive", "Цепочка изменилась во время повторной сверки", nodes=repeated
            )
        return result(
            "passed",
            "Статус повторился, перевод найден один раз в каноническом блоке",
            blocks=found,
            nodes=repeated,
        )

    async def delivery(self):
        if not self.run["tx"]:
            return result("inconclusive", "Укажите TxID или сначала отправьте тестовый перевод")
        return self.status_result(await self.statuses())

    async def retry_delivery(self):
        if not self.run["tx"]:
            return result("inconclusive", "Укажите TxID или сначала отправьте тестовый перевод")
        deadline = asyncio.get_running_loop().time() + 35
        first = await self.statuses()
        if self.status_result(first)["status"] == "passed":
            return result(
                "inconclusive",
                "Обе ноды уже видят перевод. Задержка доставки не наблюдалась",
                nodes=first,
                attempts=1,
            )
        current = first
        attempts = 1
        while (
            self.status_result(current)["status"] == "inconclusive"
            and len(current) >= 2
            and any(row["status"] == "NOT_FOUND" for row in current.values())
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(1)
            current = await self.statuses()
            attempts += 1
        return self.status_result(current, first=first, attempts=attempts)

    async def reorg(self):
        observed = []
        async with self.live.lock:
            for i, (store, _) in self.live.nodes.items():
                previous = set(self.live.tip_history[i])
                current = await store.canonical_hashes_at(
                    sorted({height for height, _ in previous})
                )
                for height, old in sorted(previous):
                    if height in current and current[height] != old:
                        observed.append(
                            {
                                "node": i,
                                "height": height,
                                "old": old.hex(),
                                "current": current[height].hex(),
                            }
                        )
        if observed:
            return result(
                "passed",
                "Подтверждена смена ранее наблюдавшейся канонической вершины",
                changes=observed,
            )
        return result(
            "inconclusive", "Смена канонической ветви в сохранённых наблюдениях не зафиксирована"
        )

    async def equal(self):
        async with self.live.lock:
            if len(self.live.nodes) < 2:
                return result("inconclusive", "Для сравнения ветвей нужны две локальные ноды")
            histories: dict[int, set[str]] = {}
            for i in self.live.nodes:
                history = self.live.tip_history[i]
                for height, digest in history:
                    histories.setdefault(height, set()).add(digest.hex())
            stores = [store for store, _ in self.live.nodes.values()]
            summaries = [await store.canonical_summary() for store in stores]
            height = min(item[1] for item in summaries)
            heights = sorted({height, *(h for h in histories if h <= height)})
            current = [await store.canonical_hashes_at(heights) for store in stores]
            if [await store.canonical_summary() for store in stores] != summaries:
                return result("inconclusive", "Канонический индекс изменился во время сверки")
            common = [hashes.get(height) for hashes in current]
            for hashes in current:
                for h, digest in hashes.items():
                    if h in histories:
                        histories[h].add(digest.hex())
        different = {h: sorted(hashes) for h, hashes in histories.items() if len(hashes) > 1}
        if len({summary[0] for summary in summaries}) > 1:
            return result("failed", "У локальных нод различается genesis")
        if None in common:
            return result("inconclusive", "Канонический индекс изменился во время сверки")
        if len(set(common)) > 1:
            return result(
                "inconclusive",
                "На общей высоте ноды ещё расходятся",
                height=height,
                hashes=[item.hex() for item in common],
            )
        if not different:
            return result(
                "inconclusive",
                "На общей высоте хеш совпал, конкурирующих вершин в истории нет",
                height=height,
            )
        return result(
            "passed",
            "Наблюдались разные вершины, сейчас канонические хеши на общей высоте совпадают",
            height=height,
            competing=different,
        )

    async def peers(self):
        snapshot = await self.live.snapshot()
        synchronized = []
        for node in snapshot["nodes"]:
            for peer in node["connections"]:
                self.live.emit(
                    node["address"], peer["address"], "hashes", node["tip"], height=node["height"]
                )
                if (
                    peer["synced"]
                    and peer["height"] == node["height"]
                    and peer["tip"] == node["tip"]
                ):
                    synchronized.append(
                        {"node": node["id"], "peer": peer["address"], "height": node["height"]}
                    )
        if synchronized:
            return result(
                "passed", "Найдены активные пиры с совпадающими вершинами", sessions=synchronized
            )
        return result("inconclusive", "Пиры с подтверждённой общей вершиной пока не найдены")

    async def node_membership(self):
        snapshot = await self.live.snapshot()
        local_nodes = snapshot["nodes"]
        if len(local_nodes) < 2:
            return result(
                "inconclusive",
                "Для проверки состава сети нужны минимум две запущенные локальные ноды",
                nodes=[n["id"] for n in local_nodes],
            )
        for node in local_nodes:
            for peer in node["connections"]:
                self.live.emit(
                    node["address"], peer["address"], "hashes", node["tip"], height=node["height"]
                )
        genesis_set = {node["genesis"] for node in local_nodes}
        if len(genesis_set) > 1:
            return result(
                "failed", "У локальных нод различается genesis", genesis=sorted(genesis_set)
            )
        tips = {node["tip"] for node in local_nodes}
        heights = {node["id"]: node["height"] for node in local_nodes}
        addresses_match = all(
            node["chain_addresses"] == local_nodes[0]["chain_addresses"] for node in local_nodes
        )
        remote_online = []
        if self.live.registry is not None:
            local_identities = {node["identity"] for node in local_nodes}
            local_addrs = {node["address"] for node in local_nodes}
            remote_online = [
                {
                    "id": r["id"],
                    "address": r["address"],
                    "height": r["height"],
                    "tip": r["tip"],
                }
                for r in self.live.registry.list_nodes()
                if r["online"]
                and r["id"] not in local_identities
                and r["address"] not in local_addrs
            ]
        active_sessions = sum(len(node["connections"]) for node in local_nodes)
        shard_ok = True
        async with self.live.lock:
            for store, _ in self.live.nodes.values():
                _, height, digest = await store.canonical_summary()
                block = await store.read_block(digest)
                if block is None or block.block_hash != digest or block.header.height != height:
                    shard_ok = False
        if not shard_ok:
            return result(
                "failed", "Шард не подтвердил текущую вершину одной из нод", heights=heights
            )
        if active_sessions == 0:
            return result("inconclusive", "Нет активных P2P-сессий между нодами", heights=heights)
        if len(tips) > 1 or not addresses_match:
            return result(
                "inconclusive",
                "Ноды ещё синхронизируются: вершины или балансы временно различаются",
                heights=heights,
                tips=sorted(tips),
                remote_peers=remote_online,
            )
        return result(
            "passed",
            f"Ноды синхронизированы: {len(local_nodes)} лок. и {len(remote_online)} внеш., общая вершина #{local_nodes[0]['height']}",
            heights=heights,
            tip=local_nodes[0]["tip"],
            sessions=active_sessions,
            remote_peers=remote_online,
        )

    async def blocks(self, check, depth=8):
        rows = []
        async with self.live.lock:
            if not self.live.nodes:
                return result("inconclusive", "Локальные ноды остановлены")
            for i, (store, _) in self.live.nodes.items():
                summary = await store.canonical_summary()
                _, tip, _ = summary
                indices = list(range(max(0, tip - depth + 1), tip + 1))
                heights = list(dict.fromkeys([max(0, indices[0] - 1), *indices]))
                hashes = await store.canonical_hashes_at(heights)
                failure = None
                for height in indices:
                    digest = hashes.get(height)
                    try:
                        block = await store.read_block(digest) if digest else None
                    except grpc.aio.AioRpcError as error:
                        return result(
                            "failed" if check == "shard" else "inconclusive",
                            f"Шард ноды {i} не вернул блок #{height}",
                            node=i,
                            height=height,
                            code=error.code().name,
                        )
                    if block is None or block.header.height != height or block.block_hash != digest:
                        failure = "Индекс и тело блока расходятся"
                    elif check == "proof" and height and not block.has_valid_proof():
                        failure = "Блок не проходит проверку Proof of Work"
                    elif (
                        check == "parent"
                        and height
                        and bytes.fromhex(block.header.prev_hash) != hashes.get(height - 1)
                    ):
                        failure = "Родитель не совпадает с каноническим индексом"
                    if failure:
                        break
                pending = await store.pending_write()
                if await store.canonical_summary() != summary:
                    return result(
                        "inconclusive", "Цепочка изменилась во время проверки; повторите её", node=i
                    )
                if failure:
                    return result("failed", failure, node=i, height=height)
                rows.append({"node": i, "from": indices[0], "to": tip, "pending": pending})
        if check in {"proof", "parent"} and not any(row["to"] > 0 for row in rows):
            return result("inconclusive", "Цепочка пока содержит только genesis", nodes=rows)
        if check == "index" and any(row["pending"] for row in rows):
            return result(
                "inconclusive",
                "Канонические блоки читаются, остались отложенные записи",
                nodes=rows,
            )
        messages = {
            "proof": "Проверены хеши, PoW и разбор тел выбранных блоков",
            "parent": "Родители выбранных блоков совпадают с каноническим индексом",
            "index": "Выбранные записи индекса совпали с телами на шардах",
            "shard": "Вершины прочитаны с шардов и совпали с индексом",
        }
        return result("passed", messages[check], nodes=rows)

    async def validate(self):
        return await self.blocks("proof")

    async def index(self):
        return await self.blocks("index")

    async def parents(self):
        return await self.blocks("parent")

    async def shards(self):
        return await self.blocks("shard", depth=1)


@router.get("")
async def scenario_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.live_scenarios.snapshot()


@router.post("")
async def launch_scenario(request: Request, launch: Launch):
    operator(request)
    return request.app.state.live_scenarios.start(launch.case, launch.tx)


@router.post("/demo/{tx_id}")
async def start_demo(request: Request, tx_id: TxID):
    operator(request)
    return request.app.state.live_scenarios.start("demo", tx_id)


@router.post("/stop")
async def stop_scenario(request: Request):
    operator(request)
    return await request.app.state.live_scenarios.stop()
