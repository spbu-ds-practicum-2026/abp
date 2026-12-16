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

    async def test_e2e(self):
        await self.exercise("all")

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
