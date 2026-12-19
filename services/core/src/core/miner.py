from asyncio import to_thread
from time import time
from typing import Protocol

from .block import BLOCK_REWARD, MAX_BLOCK_TRANSACTIONS, Block, BlockHeader, calculate_merkle_root
from .transaction import Transaction, TxOutput


class StopSignal(Protocol):
    def is_set(self) -> bool: ...


class Miner:
    progress = None

    def mine(self, block: Block, stop: StopSignal | None = None) -> bool:
        """Подобрать nonce для текущей сложности блока."""
        bits = block.header.difficulty_bits
        if type(bits) is not int or not 0 <= bits <= 256:
            raise ValueError("Сложность должна быть целым числом от 0 до 256")

        while not block.has_valid_proof():
            if self.progress is not None and block.header.nonce % 4096 == 0:
                self.progress(block)
            if stop is not None and block.header.nonce % 1024 == 0 and stop.is_set():
                return False
            block.header.nonce += 1
        if self.progress is not None:
            self.progress(block)
        return True

    def build_next_block(
        self,
        parent: Block,
        regular_transactions: tuple[Transaction, ...],
        miner_address: str,
    ) -> Block:
        """Собрать кандидат поверх переданного родителя."""
        # Coinbase создаётся здесь, а не берётся из мемпула. Входов нет:
        # это новые монеты за работу майнера, а не перевод с чужого адреса.
        coinbase = Transaction(
            inputs=(),
            outputs=(TxOutput(miner_address, BLOCK_REWARD),),
            coinbase_height=parent.header.height + 1,
        )
        # Награда тоже входит в дерево Меркла и защищена Proof of Work блока.
        transactions = (coinbase, *regular_transactions[:MAX_BLOCK_TRANSACTIONS])
        header = BlockHeader(
            height=parent.header.height + 1,
            prev_hash=parent.block_hash.hex(),
            tx_root=calculate_merkle_root(transactions),
            timestamp=max(int(time()), parent.header.timestamp),
            difficulty_bits=parent.header.difficulty_bits,
            nonce=0,
        )
        return Block(header, transactions)

    async def mine_next_block(
        self,
        parent: Block,
        regular_transactions: tuple[Transaction, ...],
        miner_address: str,
    ) -> Block:
        """Добыть кандидат поверх переданного родителя. Приём запускает узел."""
        block = self.build_next_block(parent, regular_transactions, miner_address)
        await to_thread(self.mine, block)
        return block
