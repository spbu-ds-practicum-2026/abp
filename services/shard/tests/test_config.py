import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dature.errors import DatureConfigError
from shard.config import ShardConfig, load_config


class ShardConfigTest(unittest.TestCase):
    def test_command_line_overrides_environment_and_toml(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                'database = "custom.db"\nhost = "0.0.0.0"\nport = 5101\n', encoding="utf-8"
            )
            parser = argparse.ArgumentParser()
            parser.add_argument("--port")
            with (
                patch.dict(os.environ, {"SHARD_PORT": "5200"}, clear=True),
                patch("sys.argv", ["shard", "--port", "5300"]),
            ):
                self.assertEqual(load_config(path=path), ShardConfig("custom.db", "0.0.0.0", 5200))
                self.assertEqual(
                    load_config(path=path, parser=parser), ShardConfig("custom.db", "0.0.0.0", 5300)
                )

    def test_invalid_port_is_rejected(self) -> None:
        with (
            patch.dict(os.environ, {"SHARD_PORT": "65536"}, clear=True),
            self.assertRaises(DatureConfigError),
        ):
            load_config()
