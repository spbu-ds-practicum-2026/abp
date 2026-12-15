import os
import unittest
from unittest.mock import patch

from dature.errors import DatureConfigError
from miner.config import load_config


class ConfigTest(unittest.TestCase):
    def test_address_is_required(self) -> None:
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(DatureConfigError):
            load_config()

    def test_address_must_be_lowercase_sha256(self) -> None:
        for invalid in ("wrong", "AB" * 32):
            with (
                self.subTest(address=invalid),
                patch.dict(os.environ, {"MINER_ADDRESS": invalid}, clear=True),
            ):
                with self.assertRaises(DatureConfigError) as error:
                    load_config()
                self.assertIn("MINER_ADDRESS", repr(error.exception))

    def test_valid_config(self) -> None:
        with patch.dict(os.environ, {"MINER_ADDRESS": "ab" * 32}, clear=True):
            config = load_config()
        self.assertEqual(config.miner_address, "ab" * 32)
        self.assertEqual(config.node_endpoint, "127.0.0.1:5052")
