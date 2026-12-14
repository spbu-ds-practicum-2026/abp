from asyncio import to_thread
from time import time

from .block import Block, BlockHeader, calculate_merkle_root
from .blockchain import BLOCK_REWARD
from .transaction import Transaction, TxOutput


class Miner:
    def mine(self, block: Block) -> bool:
        """Подобрать nonce для текущей сложности блока."""
        bits = block.header.difficulty_bits
        if type(bits) is not int or not 0 <= bits <= 256:
            raise ValueError("Сложность должна быть целым числом от 0 до 256")

        while not block.has_valid_proof():
            block.header.nonce += 1
        return True

    async def mine_next_block(
        self, parent: Block, regular_transactions: tuple[Transaction, ...], miner_address: str
    ) -> Block:
        """Добыть кандидат поверх переданного родителя. Приём запускает узел."""
        # Coinbase создаётся здесь, а не берётся из мемпула. Входов нет:
        # это новые монеты за работу майнера, а не перевод с чужого адреса.
        coinbase = Transaction(
            inputs=(),
            outputs=(TxOutput(miner_address, BLOCK_REWARD),),
            coinbase_height=parent.header.height + 1,
        )
        # Награда тоже входит в дерево Меркла и защищена Proof of Work блока.
        transactions = (coinbase, *regular_transactions)
        header = BlockHeader(
            height=parent.header.height + 1,
            prev_hash=parent.block_hash.hex(),
            tx_root=calculate_merkle_root(transactions),
            timestamp=max(int(time()), parent.header.timestamp),
            difficulty_bits=parent.header.difficulty_bits,
            nonce=0,
        )
        block = Block(header, transactions)
        await to_thread(self.mine, block)
        return block
