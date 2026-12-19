"""Measure transaction acceptance and confirmation on isolated OBS networks.

Run with ``python -m obs.benchmark --transactions 10 --nodes 1 2 3``.
The result is JSON so repeated measurements can be compared without hand timing.
"""

import argparse
import asyncio
import hashlib
import json
import sys
from contextlib import redirect_stdout
from time import perf_counter

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .network import check
from .scenarios import Scenarios


async def measure(node_count: int, transaction_count: int) -> dict:
    async def no_events(*_args):
        pass

    lab = Scenarios(no_events)
    try:
        allocations = {}
        for index in range(transaction_count):
            sender = f"S{index}"
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes_raw()
            lab.keys[sender] = key
            lab.public[sender] = public
            lab.addresses[sender] = hashlib.sha256(public).hexdigest()
            allocations[lab.addresses[sender]] = 10
        lab.genesis.write_text(json.dumps(allocations))
        await lab.setup(node_count)
        submitted_at = {}
        started = perf_counter()
        for index in range(transaction_count):
            label = f"B{index}"
            await lab.transfer(label, "N1", f"S{index}", "B", 1)
            submitted_at[label] = perf_counter()
        accepted_at = perf_counter()
        await lab.mine("N1")
        confirmed_at = perf_counter()
        for name, node in lab.nodes.items():
            state = node.snapshot(lab.addresses, lab.tx)
            check(state["height"] == 1, f"{name} не получил блок")
            check(
                all(len(state["tx"][label]["hits"]) == 1 for label in submitted_at),
                f"{name} не подтвердил все транзакции",
            )
        latencies = [confirmed_at - moment for moment in submitted_at.values()]
        return {
            "nodes": node_count,
            "transactions": transaction_count,
            "accepted_tps": round(transaction_count / (accepted_at - started), 3),
            "confirmed_tps": round(transaction_count / (confirmed_at - started), 3),
            "confirmation_latency_seconds": {
                "min": round(min(latencies), 3),
                "mean": round(sum(latencies) / len(latencies), 3),
                "max": round(max(latencies), 3),
            },
        }
    finally:
        await lab.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transactions", type=int, default=10)
    parser.add_argument("--nodes", type=int, nargs="+", default=[1, 2, 3])
    args = parser.parse_args()
    if args.transactions < 1 or any(n < 1 for n in args.nodes):
        parser.error("transactions and nodes must be positive")

    async def run():
        return [await measure(count, args.transactions) for count in args.nodes]

    with redirect_stdout(sys.stderr):
        measurements = asyncio.run(run())
    print(json.dumps(measurements, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
