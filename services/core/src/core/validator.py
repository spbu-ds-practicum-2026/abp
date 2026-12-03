from .blockchain import Blockchain
from node.storage.mempool import Mempool
from .transaction import Transaction, UTXOSet


class Validator:
    def __init__(self, blockchain: Blockchain, mempool: Mempool) -> None:
        self.blockchain = blockchain
        self.mempool = mempool

    def revalidate_mempool(self) -> UTXOSet:
        """Удалить недействительные tx и вернуть копию UTXO с учётом мемпула."""
        # Проверяем на копии, чтобы сохранить выходы в основной цепочке.
        staged_utxos = UTXOSet()
        staged_utxos.outputs = self.blockchain.utxo_set.outputs.copy()

        # Родительская транзакция уже в мемпуле к моменту приёма зависимой.
        for transaction in self.mempool.get_transactions():
            try:
                staged_utxos.apply(transaction, self.blockchain.verify_signature)
            except ValueError:
                self.mempool.remove(transaction.tx_id)

        return staged_utxos

    def accept_transaction(self, transaction: Transaction) -> bool:
        """Добавить проверенную tx; дубликат — False, неверная tx — ValueError."""
        # Награду создаёт майнер при сборке блока, клиент не отправляет её в мемпул.
        if transaction.is_coinbase:
            raise ValueError("Coinbase нельзя отправлять в мемпул")
        staged_utxos = self.revalidate_mempool()
        if self.mempool.get(transaction.tx_id) is not None:
            return False #Если транзакция уже в мемпуле то отклонить 

        # Пробуем добавить в UTXO транзакцию( првоерка подписи и наличия выходов) 
        staged_utxos.apply(transaction, self.blockchain.verify_signature)
        return self.mempool.add(transaction)

    def get_valid_transactions(self) -> tuple[Transaction, ...]:
        """Вернуть актуальные транзакции мемпула для сборки блока."""
        self.revalidate_mempool()
        return self.mempool.get_transactions()
