import hashlib
import json
from dataclasses import dataclass

from .difficulty import MAX_WORK, SCALE, TARGET_SECONDS, retarget
from .transaction import Transaction, TxOutput, UTXOSet, is_valid_address

BLOCK_REWARD = 50
MAX_BLOCK_TRANSACTIONS = 100


def calculate_merkle_root(
    transactions: list[Transaction] | tuple[Transaction, ...],
) -> str:
    # Листья дерева — tx_id транзакций в том же порядке, что и в блоке.
    level = [bytes.fromhex(transaction.tx_id) for transaction in transactions]

    if not level:
        return hashlib.sha256(b"").hexdigest()

    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])

        level = [
            hashlib.sha256(level[index] + level[index + 1]).digest()
            for index in range(0, len(level), 2)
        ]

    return level[0].hex()


@dataclass
class BlockHeader:
    height: int  # Порядковый номер блока в цепочке
    prev_hash: str
    tx_root: str  # Корень дерева Меркла транзакций
    timestamp: int
    difficulty_bits: int
    nonce: int
    version: int = 1  # Версия блока
    work: int = 0
    elapsed: int = 0

    @property
    def block_work(self) -> int:
        return self.work if self.version == 2 else SCALE << self.difficulty_bits

    def next_work(self) -> int:
        if self.version == 1:
            return self.block_work
        return retarget(self.work, self.elapsed)

    def next_elapsed(self, timestamp: int) -> int:
        # Genesis and legacy timestamps must not distort the first adjustment.
        return timestamp - self.timestamp if self.version == 2 else TARGET_SECONDS

    def to_bytes(self) -> bytes:
        data = {
            "version": self.version,
            "height": self.height,
            "prev_hash": self.prev_hash,
            "tx_root": self.tx_root,
            "timestamp": self.timestamp,
            "difficulty_bits": self.difficulty_bits,
            "nonce": self.nonce,
        }

        if self.version == 2:
            data.update(work=self.work, elapsed=self.elapsed)
        text = json.dumps(
            data,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        return text.encode("utf-8")

    @property
    def block_hash(self) -> bytes:
        return hashlib.sha256(self.to_bytes()).digest()

    def has_valid_proof(self) -> bool:
        # difficulty_bits — число нулевых битов в начале хеша.
        if not 0 <= self.difficulty_bits <= 256:
            return False
        if self.version == 2:
            if not SCALE <= self.work <= MAX_WORK:
                return False
            target = MAX_WORK // self.work
        elif self.version == 1:
            target = 1 << (256 - self.difficulty_bits)
        else:
            return False
        return int.from_bytes(self.block_hash, "big") < target


class Block:
    def __init__(
        self,
        header: BlockHeader,
        transactions: list[Transaction] | tuple[Transaction, ...],
    ) -> None:
        self.transactions = tuple(transactions)

        tx_root = calculate_merkle_root(self.transactions)
        if header.tx_root != tx_root:
            raise ValueError("Корень Меркла не совпадает со списком транзакций")

        self.header = header

    def to_bytes(self) -> bytes:
        # Сохраняем в одном JSON заголовок и полные транзакции
        block_data = {
            "header": json.loads(self.header.to_bytes()),
            "transactions": [
                json.loads(transaction.to_bytes()) for transaction in self.transactions
            ],
        }

        block_text = json.dumps(
            block_data,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        return block_text.encode("utf-8")

    @classmethod
    def from_bytes(cls, payload: bytes) -> Block:
        """Восстановить блок из JSON, записанного методом to_bytes."""
        # Неверная форма сетевого сообщения остаётся ValueError для вызывающего валидатора.
        try:
            data = json.loads(payload.decode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise ValueError("Некорректный JSON блока") from error
        if not isinstance(data, dict):
            raise ValueError("Блок должен быть JSON-объектом")  # noqa: TRY004

        header = data.get("header")
        transactions = data.get("transactions")
        if not isinstance(header, dict) or not isinstance(transactions, list):
            raise ValueError("Блок должен содержать заголовок и список транзакций")  # noqa: TRY004

        integer_fields = ("version", "height", "timestamp", "difficulty_bits", "nonce")
        if header.get("version") == 2:
            integer_fields += ("work", "elapsed")
        hash_fields = ("prev_hash", "tx_root")
        if header.keys() != set(integer_fields + hash_fields):
            raise ValueError("В заголовке блока неверный набор полей")
        if any(type(header[field]) is not int for field in integer_fields):
            raise ValueError("Числовые поля заголовка блока должны быть целыми числами")
        for field in hash_fields:
            value = header[field]
            if (
                not isinstance(value, str)
                or len(value) != 64
                or any(char not in "0123456789abcdef" for char in value)
            ):
                raise ValueError(f"{field} должен быть SHA-256 в нижнем hex-регистре")

        if "genesis_outputs" in data:
            if transactions or not isinstance(data["genesis_outputs"], list):
                raise ValueError("Genesis-блок должен содержать только начальные выходы")
            initial = UTXOSet()
            for entry in data["genesis_outputs"]:
                if not isinstance(entry, list) or len(entry) != 4:
                    raise ValueError("Неверный начальный выход genesis-блока")
                tx_id, index, recipient, amount = entry
                if (
                    not isinstance(tx_id, str)
                    or len(tx_id) != 64
                    or any(char not in "0123456789abcdef" for char in tx_id)
                    or type(index) is not int
                    or index < 0
                    or not is_valid_address(recipient)
                    or type(amount) is not int
                    or not 1 <= amount < 1 << 64
                ):
                    raise ValueError("Неверный начальный выход genesis-блока")
                initial.add(tx_id, index, TxOutput(recipient, amount))
            genesis = GenesisBlock(
                difficulty_bits=header["difficulty_bits"],
                timestamp=header["timestamp"],
                initial_utxos=initial,
            )
            if genesis.header != BlockHeader(**header):
                raise ValueError("Genesis-блок не соответствует начальным выходам")
            return genesis

        return cls(
            BlockHeader(**header),
            tuple(Transaction.from_dict(transaction) for transaction in transactions),
        )

    @property
    def block_hash(self) -> bytes:
        return self.header.block_hash

    def has_valid_proof(self) -> bool:
        return self.header.has_valid_proof()


class GenesisBlock(Block):
    def __init__(
        self,
        difficulty_bits: int = 20,
        timestamp: int = 0,
        *,
        initial_utxos: UTXOSet | None = None,
    ) -> None:
        if initial_utxos is None:
            initial_utxos = UTXOSet()
        self._outputs = tuple(
            (tx_id, index, output.recipient, output.amount)
            for (tx_id, index), output in sorted(initial_utxos.outputs.items())
        )
        commitment = {
            "difficulty_bits": difficulty_bits,
            "block_reward": BLOCK_REWARD,
            "max_block_txs": MAX_BLOCK_TRANSACTIONS,
            "initial_outputs": self._outputs,
        }
        tx_root = hashlib.sha256(
            json.dumps(
                commitment, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode()
        ).hexdigest()
        self.header = BlockHeader(
            height=0,
            prev_hash="0" * 64,
            tx_root=tx_root,
            timestamp=timestamp,
            difficulty_bits=difficulty_bits,
            nonce=0,
        )
        self.transactions = ()

    @property
    def initial_utxos(self) -> UTXOSet:
        result = UTXOSet()
        for tx_id, index, recipient, amount in self._outputs:
            result.add(tx_id, index, TxOutput(recipient, amount))
        return result

    def to_bytes(self) -> bytes:
        data = json.loads(super().to_bytes())
        data["genesis_outputs"] = self._outputs
        return json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
