"""Independent integration cases. No changes to the production consensus rules."""

import asyncio
from copy import deepcopy
from dataclasses import replace

import grpc
from core.block import Block, calculate_merkle_root
from core.miner import Miner
from node.grpc.service import transaction_to_message
from node.p2p.service import ProtocolError

from .network import check, rpc
from .scenarios import sign


def variants(block, wrong):
    reward, tx = block.transactions
    for name in (
        "Высота",
        "Время",
        "Сложность",
        "PoW",
        "tx_root",
        "Лишняя награда",
        "Сумма награды",
        "101 перевод",
        "Подпись",
        "Копия txId",
    ):
        bad = deepcopy(block)
        h = bad.header
        match name:
            case "Высота":
                h.height += 1
            case "Время":
                h.timestamp = 1
            case "Сложность":
                h.difficulty_bits += 1
            case "PoW":
                while bad.has_valid_proof():
                    h.nonce += 1
            case "Лишняя награда":
                bad.transactions += (replace(reward, coinbase_height=100),)
            case "Сумма награды":
                bad.transactions = (
                    replace(reward, outputs=(replace(reward.outputs[0], amount=51),)),
                    tx,
                )
            case "101 перевод":
                bad.transactions = (reward,) + tuple(
                    replace(tx, outputs=(replace(tx.outputs[0], amount=i),)) for i in range(1, 102)
                )
            case "Подпись":
                bad.transactions = (reward, wrong)
            case "Копия txId":
                bad.transactions += (tx,)
        h.tx_root = "00" * 32 if name == "tx_root" else calculate_merkle_root(bad.transactions)
        if name != "PoW":
            Miner().mine(bad)
        yield name, bad


async def invalid(lab):
    await lab.setup()
    await lab.transfer("T1", "N1", "A", "B", 100)
    await lab.mine()
    tx = lab.tx["T2"] = await lab.prepare("N1", "A", "C", 20)
    wrong = sign(tx, lab.keys["B"])
    spent = replace(tx, inputs=lab.tx["T1"].inputs)
    unknown = replace(tx, inputs=(replace(tx.inputs[0], previous_tx_id="00" * 32),))
    duplicate = replace(tx, inputs=tx.inputs * 2)
    excess = replace(tx, outputs=(replace(tx.outputs[0], amount=1001),))
    baseline = lab.snapshot()["nodes"]
    for name, bad in [
        ("Чужая подпись", wrong),
        ("Неизвестный выход", unknown),
        ("Потраченный выход", spent),
        ("Повтор входа", duplicate),
        ("Превышение суммы", excess),
    ]:
        if bad is not wrong:
            bad = sign(bad, lab.keys["A"])
        try:
            await lab.nodes["N1"].client.submit_transaction(
                rpc.SubmitTransactionRequest(signed_transaction=transaction_to_message(bad))
            )
        except grpc.aio.AioRpcError as e:
            check(
                e.code() in (grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.FAILED_PRECONDITION),
                str(e),
            )
            await lab.event(
                "W", "N1", "SubmitTransaction", f"{name} · {e.details()}", "warn", txId=bad.tx_id
            )
        else:
            raise AssertionError(name)
        check(lab.snapshot()["nodes"] == baseline, "Изменение после отказа gRPC")
    good = await lab.build("N1", (tx,))
    for name, bad in variants(good, wrong):
        for n, node in lab.nodes.items():
            try:
                await node.store.accept_peer_block(Block.from_bytes(bad.to_bytes()))
            except ValueError as e:
                if name == "Копия txId":
                    check("повторяющийся txId" in str(e), str(e))
                await lab.event(
                    "P", n, "Reject", f"{name} · {e}", "warn", hash=bad.block_hash.hex()
                )
            else:
                raise AssertionError(f"{n} принял {name}")
            check(
                node.snapshot(lab.addresses, lab.tx) == baseline[n], f"{n} изменился после отказа"
            )
    for n, node in lab.nodes.items():
        check(await node.store.accept_peer_block(good), "Контрольный блок отклонён")
        await lab.committed(n, good)
    await lab.audit((880, 100, 20), [])


async def equal(lab):
    await lab.setup(1)
    await lab.transfer("T1", "N1", "A", "B", 100)
    node = lab.nodes["N1"]
    x = await lab.build("N1")
    y = await lab.build("N1", (), miner="M2")
    z = await lab.build("N1", (), miner="M2", parent=y)
    for block, expected, reason in [
        (x, True, "X1 принят · T1 включена"),
        (y, False, "Y1 той же высоты · остаётся X1"),
        (z, True, "Y2 длиннее · T1 возвращена в мемпул"),
    ]:
        check(await node.store.accept_peer_block(block) == expected, reason)
        await lab.event("P", "N1", "Fork choice", reason, hash=block.block_hash.hex())
        await lab.committed("N1", block)
        if block is y:
            check((await node.store.get_tip_header()).block_hash == x.block_hash, reason)
    await lab.status("N1", "T1", "PENDING", 0)
    check(node.snapshot(lab.addresses, lab.tx)["balances"]["M1"] == 0, "Награда не отменена")
    await lab.mine()
    await lab.status("N1", "T1", "CONFIRMED", 1)
    await lab.audit((900, 100, 0), [])


async def restart(lab):
    await lab.setup(1)
    await lab.mine(times=3)
    node = lab.nodes["N1"]
    candidate = await lab.build("N1")
    sibling = await lab.build("N1", (), miner="M2")
    before = node.snapshot(lab.addresses, lab.tx)
    # Stop exactly between the two production calls in append_validated_block.
    await node.storage.save_validated_block(candidate)
    await node.stack.aclose()
    await lab.event(
        "N1",
        "N1A",
        "Stop",
        "Блок записан на A · узел остановлен до фиксации вершины",
        "warn",
        hash=candidate.block_hash.hex(),
    )
    await node.start(lab.genesis)
    after = node.snapshot(lab.addresses, lab.tx)
    check(
        all(before[k] == after[k] for k in ("hash", "index", "outputs", "balances")),
        "Незавершённая запись изменила вершину",
    )
    await lab.event("N1A", "N1", "Restart", "Восстановлена вершина #3 · повтор блока #4")
    check(await node.store.accept_peer_block(candidate), "Повтор не изменил вершину")
    check(not await node.store.accept_peer_block(sibling), "Смена ветви при равной высоте")
    await lab.committed("N1", candidate)
    await lab.committed("N1", sibling)
    hashes = await node.store.canonical_hashes_at(list(range(5)))
    for h in range(1, 5):
        block = await node.store.read_block(hashes[h])
        check(block.header.prev_hash == hashes[h - 1].hex(), "Цепь разорвана")
        await lab.event(
            "N1" + "AB"[h // 2 % 2],
            "N1",
            "GetBlock",
            f"#{h} · prev_hash совпадает",
            hash=hashes[h].hex(),
        )
    state = node.snapshot(lab.addresses, lab.tx)
    check(
        len([r for r in state["blocks"] if r["h"] == 4 and r["shard"] == "A"]) == 2
        and state["balances"]["M1"] == 200,
        "Ошибка повторной записи",
    )
    await lab.audit((1000, 0, 0), [])


async def parent(lab):
    await lab.add("N1")
    await lab.add("N2")
    await lab.add("N3", foreign=True)
    await lab.mine("N2", 2)
    try:
        await lab.connect("N1", "N3")
    except EOFError, ProtocolError, ConnectionError:
        await lab.event("N3", "N1", "hello", "Другой genesis · соединение закрыто", "warn")
    else:
        raise AssertionError("Принят несовместимый пир")
    hello = await lab.connect("N1", "N2")
    await lab.event("N2", "N1", "hello", "Совместимая сеть · получена вершина X2", hello=hello)
    block = await lab.nodes["N2"].store.get_tip_block()
    node = lab.nodes["N1"]
    try:
        await node.store.accept_peer_block(block)
    except ValueError as e:
        check(
            "Unknown block parent" in str(e) and (await node.store.get_tip_header()).height == 0,
            str(e),
        )
        await lab.event(
            "N2",
            "N1",
            "X2",
            "Нет X1 · стенд запускает поиск общего предка",
            "warn",
            parent=block.header.prev_hash,
        )
    else:
        raise AssertionError("Принят блок без родителя")
    await lab.sync("N1", "N2")
    before = node.snapshot(lab.addresses, lab.tx)
    check(before["hash"] == block.block_hash.hex(), "Вершина не X2")
    check(
        not await node.store.accept_peer_block(block)
        and before == node.snapshot(lab.addresses, lab.tx),
        "Повтор X2 изменил состояние",
    )
    await lab.event("N2", "N1", "X2", "Повтор не изменил состояние", "ok")


async def outage(lab):
    await lab.setup(2)
    await lab.mine(times=3)
    node = lab.nodes["N1"]
    candidate = await lab.build("N2")
    before = node.snapshot(lab.addresses, lab.tx)
    await node.shard("A", False)
    digest = candidate.block_hash.hex()
    try:
        await node.store.submit_mined_block(candidate)
    except grpc.aio.AioRpcError as e:
        check(e.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED), str(e))
        await lab.event(
            "N1",
            "N1A",
            "PutBlock",
            "Шард A недоступен · запись #4 не выполнена",
            "warn",
            hash=digest,
            error=e.details(),
        )
    else:
        raise AssertionError("Запись на остановленный шард")
    check(await lab.nodes["N2"].store.submit_mined_block(candidate), "N2 не принял блок")
    await lab.committed("N2", candidate)
    after = node.snapshot(lab.addresses, lab.tx)
    check(
        all(before[k] == after[k] for k in ("hash", "outputs", "index", "balances", "blocks")),
        "N1 изменил каноническую цепочку, пока шард A был недоступен",
    )
    check(await node.store.pending_write(), "N1 не сохранил блок #4 в очереди повторной записи")
    await node.shard("A", True)
    await lab.event(
        "N1", "N1A", "Retry", "Шард A восстановлен · ждём повторной записи из очереди", hash=digest
    )
    tip = await node.store.wait_for_tip(bytes.fromhex(before["hash"]), timeout=15)
    check(tip == candidate.block_hash, "N1 не зафиксировал блок #4 после восстановления шарда A")
    try:
        async with asyncio.timeout(5):
            while await node.store.pending_write():
                await asyncio.sleep(0.1)
    except TimeoutError as e:
        raise AssertionError("Блок #4 остался в очереди N1 после фиксации") from e
    check(
        await node.store.submit_mined_block(candidate),
        "N1 не подтвердил повторную отправку зафиксированного блока #4",
    )
    await lab.committed("N1", candidate)
    check(
        sum(b["hash"] == digest for b in node.snapshot(lab.addresses, lab.tx)["blocks"]) == 1,
        "После повтора на шардах N1 должна остаться одна запись блока #4",
    )
    await lab.audit((1000, 0, 0), [])


CASES = {"i1": invalid, "i2": equal, "i3": restart, "i4": parent, "i5": outage}
