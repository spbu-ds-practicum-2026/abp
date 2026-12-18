import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from shard.healthcheck import check
from shard.service import shard_server


class ShardHealthTest(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_checks_storage_without_writing(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = root / "blocks.db"
        endpoint = f"unix:{root}/shard.sock"
        async with shard_server(database, endpoint):
            await asyncio.to_thread(check, endpoint)
            with closing(sqlite3.connect(database, autocommit=True)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM blocks").fetchone(), (0,))
                db.execute("INSERT INTO blocks VALUES (0, ?, ?)", (bytes(32), b"payload"))
                await asyncio.to_thread(check, endpoint)
                self.assertEqual(
                    db.execute("SELECT payload FROM blocks").fetchall(), [(b"payload",)]
                )
                db.execute("ALTER TABLE blocks RENAME TO missing_blocks")
                with self.assertRaisesRegex(SystemExit, "GetBlock"):
                    await asyncio.to_thread(check, endpoint)
        with self.assertRaisesRegex(SystemExit, "UNAVAILABLE"):
            await asyncio.to_thread(check, endpoint)
