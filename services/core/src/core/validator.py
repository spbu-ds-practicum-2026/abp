from dataclasses import dataclass, field

from .block import Block
from .blockchain import Blockchain, ChainState, ChainUpdate, Fork
from .core_types import TXID
from .transaction import Transaction, UTXOSet


@dataclass(frozen=True)
class MempoolSnapshot:
    transactions: tuple[Transaction, ...] = ()
    rejected: dict[TXID, str] = field(default_factory=dict)


class Validator:
    def __init__(self, blockchain: Blockchain) -> None:
        self.blockchain = blockchain

    def prepare_block(
        self, block: Block, state: ChainState, *, fork: Fork | None = None
    ) -> ChainUpdate | None:
        """Проверить полученный блок и подготовить смену вершины для узла."""
        return self.blockchain.prepare_block(block, state, fork=fork)

    def prepare_mempool(self, update: ChainUpdate, current: MempoolSnapshot) -> MempoolSnapshot:
        """Пересчитать мемпул. Узел публикует результат после фиксации цепочки."""
        confirmed = {tx.tx_id for block in update.attached for tx in block.transactions}
        candidates = {tx.tx_id: tx for tx in current.transactions if tx.tx_id not in confirmed}
        for block in reversed(update.detached):
            for tx in block.transactions[1:]:
                if tx.tx_id not in confirmed:
                    candidates.setdefault(tx.tx_id, tx)
        rejected = {
            tx_id: reason for tx_id, reason in current.rejected.items() if tx_id not in confirmed
        }
        snapshot, _ = self._revalidate(update.utxos, candidates, rejected)
        return snapshot

    def revalidate_mempool(
        self, utxos: UTXOSet, current: MempoolSnapshot
    ) -> tuple[MempoolSnapshot, UTXOSet]:
        """Вернуть обновлённый мемпул и UTXO с применёнными ожидающими транзакциями."""
        candidates = {tx.tx_id: tx for tx in current.transactions}
        return self._revalidate(utxos, candidates, current.rejected.copy())

    def _revalidate(
        self, utxos: UTXOSet, remaining: dict[TXID, Transaction], rejected: dict[TXID, str]
    ) -> tuple[MempoolSnapshot, UTXOSet]:
        staged = UTXOSet()
        staged.outputs = utxos.outputs.copy()
        accepted = []
        while remaining:
            before = len(remaining)
            for tx_id, tx in tuple(remaining.items()):
                if any(
                    entry.previous_tx_id in remaining
                    and (entry.previous_tx_id, entry.output_index) not in staged.outputs
                    for entry in tx.inputs
                ):
                    continue
                del remaining[tx_id]
                try:
                    staged.apply(tx, self.blockchain.verify_signature)
                except ValueError as error:
                    rejected[tx_id] = str(error)
                else:
                    rejected.pop(tx_id, None)
                    accepted.append(tx)
            if len(remaining) == before:
                rejected.update(
                    dict.fromkeys(remaining, "Не удалось разрешить зависимости транзакции")
                )
                break
        return MempoolSnapshot(tuple(accepted), rejected), staged

    def accept_transaction(
        self, transaction: Transaction, utxos: UTXOSet, current: MempoolSnapshot
    ) -> tuple[bool, MempoolSnapshot]:
        """Проверить транзакцию и вернуть новый снимок мемпула. Дубликат даёт False."""
        if transaction.is_coinbase:
            raise ValueError("Coinbase нельзя отправлять в мемпул")
        snapshot, staged = self.revalidate_mempool(utxos, current)
        if any(tx.tx_id == transaction.tx_id for tx in snapshot.transactions):
            return False, snapshot
        staged.apply(transaction, self.blockchain.verify_signature)
        rejected = snapshot.rejected.copy()
        rejected.pop(transaction.tx_id, None)
        return True, MempoolSnapshot((*snapshot.transactions, transaction), rejected)
