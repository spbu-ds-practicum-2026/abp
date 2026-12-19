from dataclasses import dataclass
from time import time

from .block import BLOCK_REWARD, MAX_BLOCK_TRANSACTIONS, Block, calculate_merkle_root
from .core_types import TXID
from .difficulty import SCALE
from .transaction import TxOutput, UTXOSet, VerifySignature, is_valid_address

type Outpoint = tuple[TXID, int]
type BlockUndo = tuple[dict[Outpoint, TxOutput], ...]


@dataclass(frozen=True)
class ChainState:
    """Вершина и UTXO из одного зафиксированного снимка узла."""

    tip: Block
    utxos: UTXOSet


@dataclass(frozen=True)
class DetachedBlock:
    block: Block
    undo: BlockUndo


@dataclass(frozen=True)
class Fork:
    ancestor: Block
    detached: tuple[DetachedBlock, ...]  # От текущей вершины к предку.
    attached: tuple[Block, ...]  # После предка до родителя кандидата включительно.


@dataclass(frozen=True)
class ChainUpdate:
    expected_tip: str
    detached: tuple[Block, ...]
    attached: tuple[Block, ...]  # От предка к новой вершине включительно.
    utxos: UTXOSet
    undo_by_hash: dict[str, BlockUndo]

    @property
    def tip(self) -> Block:
        return self.attached[-1]


class UnknownParentError(ValueError):
    def __init__(self, parent_hash: str) -> None:
        self.parent_hash = parent_hash
        super().__init__(f"Родитель блока неизвестен: {parent_hash}")


class Blockchain:
    def __init__(self, verify_signature: VerifySignature) -> None:
        self.verify_signature = verify_signature

    @property
    def block_reward(self) -> int:
        return BLOCK_REWARD

    def prepare_block(
        self, block: Block, state: ChainState, *, fork: Fork | None = None
    ) -> ChainUpdate | None:
        """Проверить блок на переданном снимке. Корректная боковая ветвь возвращает None.

        Узел передаёт найденного общего предка, блоки и undo-записи, а результат
        применяет только при совпадении зафиксированной вершины с expected_tip.
        """
        height = block.header.height
        if type(height) is not int or height <= 0:
            raise ValueError("Высота нового блока должна быть положительным целым числом")

        ancestor = state.tip if fork is None else fork.ancestor
        detached = () if fork is None else fork.detached
        attached = (block,) if fork is None else (*fork.attached, block)
        parent = ancestor if len(attached) == 1 else attached[-2]
        if block.header.prev_hash != parent.block_hash.hex():
            raise UnknownParentError(block.header.prev_hash)

        staged = UTXOSet()
        staged.outputs = state.utxos.outputs.copy()
        expected = state.tip.block_hash.hex()
        for entry in detached:
            previous = entry.block
            if previous.header.height <= 0 or previous.block_hash.hex() != expected:
                raise ValueError("Откатываемые блоки должны идти от текущей вершины к предку")
            self._rollback_block(previous, entry.undo, staged)
            expected = previous.header.prev_hash
        if ancestor.block_hash.hex() != expected:
            raise ValueError("Откатываемая ветвь не заканчивается у указанного предка")

        undo_by_hash: dict[str, BlockUndo] = {}
        previous = ancestor
        for current in attached:
            undo_by_hash[current.block_hash.hex()] = self._apply_block(current, previous, staged)
            previous = current

        if sum(b.header.block_work for b in attached) <= sum(
            entry.block.header.block_work for entry in detached
        ):
            return None
        return ChainUpdate(
            state.tip.block_hash.hex(),
            tuple(entry.block for entry in detached),
            attached,
            staged,
            undo_by_hash,
        )

    def _apply_block(self, block: Block, parent: Block, utxos: UTXOSet) -> BlockUndo:
        header = block.header
        previous_header = parent.header

        if header.height != previous_header.height + 1:
            raise ValueError("Высота блока должна быть на единицу больше предыдущей")
        if header.prev_hash != parent.block_hash.hex():
            raise ValueError("Блок ссылается не на переданного родителя")
        if header.version == 2:
            expected = previous_header.next_work()
            if (
                header.work != expected
                or header.difficulty_bits != (expected // SCALE).bit_length() - 1
                or header.elapsed != previous_header.next_elapsed(header.timestamp)
                or (previous_header.version == 1 and previous_header.difficulty_bits == 0)
            ):
                raise ValueError("Сложность блока не соответствует расчёту")
            if header.timestamp > int(time()) + 15:
                raise ValueError("Время блока слишком далеко в будущем")
        elif header.version != 1 or previous_header.version != 1:
            raise ValueError("Недопустимая версия блока")
        elif header.difficulty_bits != previous_header.difficulty_bits:
            raise ValueError("Сложность блока не совпадает со сложностью цепочки")
        if header.timestamp < previous_header.timestamp:
            raise ValueError("Время блока меньше времени предыдущего блока")
        if header.tx_root != calculate_merkle_root(block.transactions):
            raise ValueError("Корень Меркла не совпадает со списком транзакций")
        if not block.has_valid_proof():
            raise ValueError("Блок не прошёл Proof of Work")
        if len({transaction.tx_id for transaction in block.transactions}) != len(
            block.transactions
        ):
            raise ValueError("В блоке повторяющийся txId")
        if len(block.transactions) > MAX_BLOCK_TRANSACTIONS + 1:
            raise ValueError("Блок превышает лимит транзакций")

        # Coinbase обязана быть первой и единственной в блоке.
        if not block.transactions or not block.transactions[0].is_coinbase:
            raise ValueError("Первая транзакция блока должна быть coinbase")
        coinbase = block.transactions[0]
        if any(tx.is_coinbase for tx in block.transactions[1:]):
            raise ValueError("В блоке должна быть ровно одна coinbase")
        if coinbase.inputs:
            raise ValueError("У coinbase не должно быть входов и подписей")
        if type(coinbase.coinbase_height) is not int or coinbase.coinbase_height != header.height:
            raise ValueError("Высота coinbase должна совпадать с высотой блока")
        if len(coinbase.outputs) != 1:
            raise ValueError("Coinbase должна содержать один выход награды")
        reward = coinbase.outputs[0]
        if type(reward.amount) is not int or reward.amount != self.block_reward:
            raise ValueError("Сумма coinbase должна равняться награде за блок")
        if not is_valid_address(reward.recipient):
            raise ValueError("Адрес майнера должен быть SHA-256 в нижнем hex-регистре")

        spent_by_transaction = []
        for transaction in block.transactions[1:]:
            outpoints = [(entry.previous_tx_id, entry.output_index) for entry in transaction.inputs]
            spent = {key: utxos.outputs[key] for key in outpoints if key in utxos.outputs}
            utxos.apply(transaction, self.verify_signature)
            spent_by_transaction.append(spent)

        # Награда появляется после обычных переводов: потратить её можно
        # начиная со следующего блока, но не внутри блока, который её создал.
        utxos.add(coinbase.tx_id, 0, reward)
        return tuple(spent_by_transaction)

    @staticmethod
    def _rollback_block(block: Block, undo: BlockUndo, utxos: UTXOSet) -> None:
        # Награда применяется последней и откатывается первой.
        utxos.spend(block.transactions[0].tx_id, 0)
        for transaction, spent in reversed(tuple(zip(block.transactions[1:], undo, strict=True))):
            for index in range(len(transaction.outputs)):
                utxos.spend(transaction.tx_id, index)
            for (tx_id, index), output in spent.items():
                utxos.add(tx_id, index, output)
