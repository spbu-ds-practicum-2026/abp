import unittest

from .scenarios import Scenarios


class TestDemo(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, case):
        events = []

        async def record(*args):
            events.append(args)

        lab = Scenarios(record)
        self.addAsyncCleanup(lab.close)
        await lab.run(case)
        self.assertTrue(events)
        if case == "all":
            snapshot = lab.snapshot()["nodes"]
            self.assertEqual(len(snapshot), 4)
            self.assertEqual(snapshot["N4"]["height"], 17)
            self.assertEqual(snapshot["N4"]["total"], 1850)
            self.assertEqual(snapshot["N2"]["tx"]["X"]["status"], "REJECTED")
            self.assertEqual(sum(not b["main"] for b in snapshot["N2"]["blocks"]), 3)
            self.assertEqual([e[1] for e in events if e[2] == "Reorg"], ["N2", "N3"])
            deadline = next(i for i, e in enumerate(events) if e[2] == "Timeout")
            self.assertEqual(events[deadline - 1][1:3], ("N3", "PrepareTransaction"))
            self.assertEqual(events[deadline + 1][1:3], ("N1", "PrepareTransaction"))
        if case == "2b":
            self.assertEqual(sum(e[1:3] == ("N3", "SubmitTransaction") for e in events), 1)
            self.assertEqual(
                [e[2] for e in events if e[2] in ("transaction", "Mempool")],
                ["transaction", "Mempool"],
            )

    async def test_e2e(self):
        await self.exercise("all")

    async def test_node_membership(self):
        observations = []
        lab = None

        async def record(src, dst, op, text, kind, data):
            if op in ("Partition", "NodeJoin", "ScenarioResult"):
                observations.append((op, text, lab.snapshot()))

        lab = Scenarios(record)
        self.addAsyncCleanup(lab.close)
        await lab.run("nodes")
        partition = next(state for op, _, state in observations if op == "Partition")
        self.assertFalse(any("N3" in pair for pair in partition["links"]))
        isolated = next(state for op, text, state in observations if "продолжила работу" in text)
        self.assertEqual([isolated["nodes"][n]["height"] for n in ("N1", "N2", "N3")], [5, 5, 3])
        joined = next(state for op, _, state in observations if op == "NodeJoin")
        self.assertEqual(joined["nodes"]["N4"]["height"], 0)
        nodes = lab.snapshot()["nodes"]
        self.assertEqual(len(nodes), 4)
        self.assertEqual(len({n["hash"] for n in nodes.values()}), 1)
        self.assertTrue(all(n["tx"]["T1"]["status"] == "FINALIZED" for n in nodes.values()))

    async def test_i1(self):
        await self.exercise("i1")

    async def test_i2(self):
        await self.exercise("i2")

    async def test_i3(self):
        await self.exercise("i3")

    async def test_i4(self):
        await self.exercise("i4")

    async def test_i5(self):
        await self.exercise("i5")

    async def test_2b(self):
        await self.exercise("2b")


class TestConsole(unittest.IsolatedAsyncioTestCase):
    async def test_same_scenario_runs_in_independent_modes(self):
        import asyncio

        from .app import Console

        guided, automatic = Console(), Console(automatic=True)
        self.addAsyncCleanup(guided.close)
        self.addAsyncCleanup(automatic.close)
        await guided.control("i2", paused=True)
        await automatic.control("i2")
        async with asyncio.timeout(12):
            await automatic.task
        self.assertEqual(automatic.status, "passed")
        self.assertEqual(guided.status, "running")
        self.assertFalse(guided.gate.is_set())
        self.assertEqual(len(guided.events), 1)
        self.assertNotEqual(guided.lab.addresses["A"], automatic.lab.addresses["A"])

    async def test_pause_step_stop_and_restart(self):
        import asyncio
        import json

        from fastapi import HTTPException

        from .app import Console

        console = Console()
        await console.reset()
        stream = console.stream()
        try:
            initial = json.loads((await anext(stream)).removeprefix("data: "))
            self.assertEqual(len(initial["state"]["nodes"]), 3)
            await console.control("8x")
            await console.control("1")
            await console.control("pause")
            with self.assertRaises(HTTPException):
                await console.control("i1")
            async with asyncio.timeout(8):
                while not console.events:
                    await anext(stream)
                await console.control("step")
                while len(console.events) < 2:
                    await anext(stream)
                await asyncio.sleep(0.35)
                self.assertEqual(len(console.events), 2)
                self.assertFalse(console.gate.is_set())
                await console.control("stop")
                self.assertEqual(console.status, "stopped")
                await console.control("i2")
                await console.task
                self.assertEqual(console.status, "passed")
                self.assertEqual(console.state["nodes"]["N1"]["balances"]["B"], 100)
                await console.control("reset")
                await console.task
                self.assertEqual(console.status, "ready")
                self.assertEqual(console.state["nodes"]["N1"]["height"], 0)
        finally:
            await stream.aclose()
            if console.task and not console.task.done():
                await console.control("stop")
            await console.lab.close()
