from asyncio import Lock

from core.block import Block, BlockHeader, calculate_merkle_root
from core.blockchain import Blockchain, ChainState, DetachedBlock, Fork, UnknownParentError
from core.transaction import Transaction, TxOutput, UTXOSet
from core.validator import MempoolSnapshot, Validator


class MemoryDatabase:
    """Тестовый адаптер с отдельной записью тел и фиксацией состояния."""

    def __init__(self):
        self.bodies = {}
        self.main = {}
        self.tx_index = {}
        self.undo = {}
        self.utxos = UTXOSet()
        self.initial_outputs = {}
        self.tip_hash = None
        self.fail_commit = False
        self.commits = 0

    async def initialize(self, genesis, initial_utxos):
        genesis_hash = genesis.block_hash.hex()
        if self.tip_hash is None:
            await self.save_block(genesis)
            self.main[0] = self.tip_hash = genesis_hash
            self.utxos.outputs = initial_utxos.outputs.copy()
            self.initial_outputs = initial_utxos.outputs.copy()
        elif self.main[0] != genesis_hash or self.initial_outputs != initial_utxos.outputs:
            raise ValueError("Начальное состояние отличается от сохранённого")

    async def load_state(self):
        snapshot = UTXOSet()
        snapshot.outputs = self.utxos.outputs.copy()
        return ChainState(await self.get_block_by_hash(self.tip_hash), snapshot)

    async def get_block_by_hash(self, block_hash):
        body = self.bodies.get(block_hash)
        return None if body is None else Block.from_bytes(body)

    async def get_main_block(self, height):
        return await self.get_block_by_hash(self.main.get(height))

    async def save_block(self, block):
        self.bodies.setdefault(block.block_hash.hex(), block.to_bytes())

    async def get_undo(self, block_hash):
        return self.undo[block_hash]

    async def commit_state(self, update):
        if self.tip_hash != update.expected_tip:
            return False
        if self.fail_commit:
            raise OSError("Не удалось зафиксировать состояние")
        for block in update.attached:
            assert block.block_hash.hex() in self.bodies
        for block in update.detached:
            del self.main[block.header.height]
            for tx in block.transactions:
                del self.tx_index[tx.tx_id]
        for block in update.attached:
            block_hash = block.block_hash.hex()
            self.main[block.header.height] = block_hash
            self.tx_index.update((tx.tx_id, block_hash) for tx in block.transactions)
        self.undo.update(update.undo_by_hash)
        self.utxos.outputs = update.utxos.outputs.copy()
        self.tip_hash = update.tip.block_hash.hex()
        self.commits += 1
        return True


class MemoryMempool:
    def __init__(self):
        self.current = MempoolSnapshot()

    def snapshot(self):
        return self.current

    def replace(self, snapshot):
        self.current = snapshot


class NodeHarness:
    """Test caller that loads blocks and owns persistence, as Node will."""

    def __init__(self, verify_signature, database=None, mempool=None):
        self.blockchain = Blockchain(verify_signature)
        self.validator = Validator(self.blockchain)
        self.database = database if database is not None else MemoryDatabase()
        self.mempool = mempool if mempool is not None else MemoryMempool()
        self._block_lock = Lock()

    async def initialize(self, genesis, initial_utxos=None):
        await self.database.initialize(genesis, initial_utxos or UTXOSet())

    async def load_state(self):
        return await self.database.load_state()

    async def get_block(self, height):
        return await self.database.get_main_block(height)

    @property
    def block_reward(self):
        return self.blockchain.block_reward

    @property
    def verify_signature(self):
        return self.blockchain.verify_signature

    async def _parent(self, block):
        parent = await self.database.get_block_by_hash(block.header.prev_hash)
        if parent is None:
            raise UnknownParentError(block.header.prev_hash)
        return parent

    async def _find_fork(self, candidate, tip):
        parent = await self._parent(candidate)
        if parent.block_hash == tip.block_hash:
            return None

        detached = []
        attached = []
        while tip.block_hash != parent.block_hash:
            if tip.header.height >= parent.header.height:
                undo = await self.database.get_undo(tip.block_hash.hex())
                detached.append(DetachedBlock(tip, undo))
                tip = await self._parent(tip)
            else:
                attached.append(parent)
                parent = await self._parent(parent)
        return Fork(tip, tuple(detached), tuple(reversed(attached)))

    async def accept_block(self, block, *, expected_tip=None):
        async with self._block_lock:
            state = await self.load_state()
            if expected_tip is not None and expected_tip != state.tip.block_hash.hex():
                raise ValueError("Вершина цепочки изменилась во время майнинга")
            stored = await self.database.get_block_by_hash(block.block_hash.hex())
            if stored is not None and stored.header.height <= state.tip.header.height:
                return False
            fork = await self._find_fork(block, state.tip)
            update = self.validator.prepare_block(block, state, fork=fork)
            if stored is None:
                await self.database.save_block(block)
            if update is not None:
                mempool = self.validator.prepare_mempool(update, self.mempool.snapshot())
                if not await self.database.commit_state(update):
                    return False
                self.mempool.replace(mempool)
            return True

    async def revalidate_mempool(self):
        state = await self.load_state()
        mempool, staged = self.validator.revalidate_mempool(state.utxos, self.mempool.snapshot())
        self.mempool.replace(mempool)
        return staged

    async def get_valid_transactions(self):
        await self.revalidate_mempool()
        return self.mempool.snapshot().transactions

    async def accept_transaction(self, transaction):
        state = await self.load_state()
        accepted, snapshot = self.validator.accept_transaction(
            transaction, state.utxos, self.mempool.snapshot()
        )
        self.mempool.replace(snapshot)
        return accepted

    async def mine_next_block(self, miner, address):
        state = await self.load_state()
        snapshot, _ = self.validator.revalidate_mempool(state.utxos, self.mempool.snapshot())
        candidate = await miner.mine_next_block(state.tip, snapshot.transactions, address)
        await self.accept_block(candidate, expected_tip=state.tip.block_hash.hex())
        return candidate


def child_block(parent, miner_address, *transactions, reward=50):
    height = parent.header.height + 1
    coinbase = Transaction((), (TxOutput(miner_address, reward),), height)
    contents = (coinbase, *transactions)
    return Block(
        BlockHeader(
            height,
            parent.block_hash.hex(),
            calculate_merkle_root(contents),
            parent.header.timestamp,
            parent.header.difficulty_bits,
            0,
        ),
        contents,
    )
