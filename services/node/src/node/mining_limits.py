"""Размеры данных внутреннего Mining API при стандартном лимите gRPC 4 МиБ."""

MAX_MEMPOOL_TRANSACTION_BYTES = 3 * 1024 * 1024
MAX_BLOCK_TEMPLATE_BYTES = 4 * 1024 * 1024 - 4096
