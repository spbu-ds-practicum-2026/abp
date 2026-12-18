"""Check PMWallet balances or send a transfer and wait for confirmation."""

import argparse
import asyncio
import hashlib
import re
import sys
from pathlib import Path

import grpc
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from node.grpc.generated.pmwallet.v1 import (
    GetBalanceRequest,
    GetBalanceResponse,
    GetTransactionStatusRequest,
    NodeServiceStub,
    PrepareTransactionRequest,
    SubmitTransactionRequest,
    TransactionStatus,
)
from node.grpc.service import transaction_from_message

DEFAULT_WALLET = Path(__file__).resolve().parents[1] / "services" / "node" / "wallet.key"


def hex_address(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise argparse.ArgumentTypeError("expected 64 hexadecimal characters")
    return value.lower()


async def get_balances(
    stub: NodeServiceStub, wallets: dict[str, str]
) -> dict[str, GetBalanceResponse]:
    return {
        role: await stub.get_balance(GetBalanceRequest(address=bytes.fromhex(address)))
        for role, address in wallets.items()
    }


async def send_transfer(
    stub: NodeServiceStub,
    key: Ed25519PrivateKey,
    sender: str,
    recipient: str,
    amount: int,
    *,
    send_all: bool,
) -> str:
    public_key = key.public_key().public_bytes_raw()
    prepared = await stub.prepare_transaction(
        PrepareTransactionRequest(
            sender_public_key=public_key, recipient_address=recipient, amount=amount
        )
    )
    message = prepared.unsigned_transaction
    if message is None or not message.inputs or not message.outputs:
        raise ValueError("The node returned an incomplete transaction")
    if any(tx_input.public_key != public_key for tx_input in message.inputs):
        raise ValueError("Prepared transaction includes an input for another key")

    payment, *change = message.outputs
    if payment.recipient != recipient or payment.amount != amount:
        raise ValueError("Prepared transaction does not match the requested payment")
    if len(change) > 1 or any(output.recipient != sender or not output.amount for output in change):
        raise ValueError("Prepared transaction has unexpected change outputs")
    if send_all and change:
        raise ValueError(
            "The balance changed while preparing the transfer. Check it and try again."
        )

    signature = key.sign(transaction_from_message(message).signing_bytes())
    for tx_input in message.inputs:
        tx_input.signature = signature
    tx_id = transaction_from_message(message).tx_id
    print(f"Transaction ID: {tx_id}", flush=True)
    response = await stub.submit_transaction(SubmitTransactionRequest(signed_transaction=message))
    if response.tx_id != tx_id:
        raise ValueError(f"The node returned a different transaction ID: {response.tx_id}")
    return tx_id


async def wait_for_confirmation(stub: NodeServiceStub, tx_id: str, confirmations: int) -> None:
    request = GetTransactionStatusRequest(tx_id=tx_id)
    previous_status = None
    while True:
        response = await stub.get_transaction_status(request)
        status = response.status, response.confirmations
        if status != previous_status:
            print(f"{response.status.name}, confirmations: {response.confirmations}", flush=True)
            previous_status = status
        if response.status == TransactionStatus.REJECTED:
            raise ValueError(f"Transaction {tx_id} was rejected")
        if (
            response.status in (TransactionStatus.CONFIRMED, TransactionStatus.FINALIZED)
            and response.confirmations >= confirmations
        ):
            return
        await asyncio.sleep(2)


async def check_wallet(stub: NodeServiceStub, args: argparse.Namespace) -> None:
    key = Ed25519PrivateKey.from_private_bytes(args.key_file.read_bytes())
    sender = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()
    recipient = args.recipient or sender
    if args.send_all and recipient == sender:
        raise ValueError("--all requires a recipient other than the sender")

    wallets = {"Sender": sender}
    if recipient != sender:
        wallets["Recipient"] = recipient
    before = await get_balances(stub, wallets)
    label = "balance" if args.balance_only else "before"
    for role, balance in before.items():
        print(f"{role} {wallets[role]} {label}: {balance.balance} (block {balance.block_height})")
    if args.balance_only:
        return

    available = before["Sender"].balance
    amount = available if args.send_all else args.amount
    if not 0 < amount <= available:
        raise ValueError(f"Insufficient balance: {available}, requested amount: {amount}")

    print(f"Sending {amount} to {recipient}", flush=True)
    tx_id = await send_transfer(stub, key, sender, recipient, amount, send_all=args.send_all)
    await wait_for_confirmation(stub, tx_id, args.confirmations)

    after = await get_balances(stub, wallets)
    for role, balance in after.items():
        initial = before[role].balance
        print(
            f"{role}: {initial} -> {balance.balance} ({balance.balance - initial:+d}, "
            f"block {balance.block_height})"
        )


async def run(args: argparse.Namespace) -> None:
    if args.insecure:
        channel = grpc.aio.insecure_channel(args.node)
    else:
        channel = grpc.aio.secure_channel(args.node, grpc.ssl_channel_credentials())
    async with channel, asyncio.timeout(args.timeout):
        await asyncio.wait_for(channel.channel_ready(), timeout=10)
        stub = NodeServiceStub(channel)
        if args.tx_id:
            await wait_for_confirmation(stub, args.tx_id, args.confirmations)
        else:
            await check_wallet(stub, args)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="node.pmwallet.m-xim.ru:443", help="gRPC host:port")
    parser.add_argument(
        "--key-file",
        type=Path,
        default=DEFAULT_WALLET,
        help="path to the raw 32-byte Ed25519 key (default: services/node/wallet.key)",
    )
    parser.add_argument("--recipient", type=hex_address, help="recipient address (default: self)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--amount", type=int, default=1, help="amount to send (default: 1)")
    mode.add_argument("--all", dest="send_all", action="store_true", help="send the whole balance")
    mode.add_argument("--balance-only", action="store_true", help="show balances without sending")
    mode.add_argument("--tx-id", type=hex_address, help="watch an existing transaction")
    parser.add_argument("--confirmations", type=int, default=1, help="required confirmations")
    parser.add_argument("--timeout", type=int, default=180, help="total time limit in seconds")
    parser.add_argument("--insecure", action="store_true", help="use plain gRPC for a local node")
    args = parser.parse_args()
    if args.send_all and args.recipient is None:
        parser.error("--all requires --recipient")
    if not 1 <= args.amount < 2**64 or min(args.timeout, args.confirmations) < 1:
        parser.error("amount must be a positive uint64; timeout and confirmations must be positive")

    try:
        asyncio.run(run(args))
    except TimeoutError:
        print("Timed out. If an ID was printed, use --tx-id to resume checking.", file=sys.stderr)
        return 1
    except grpc.RpcError as error:
        print(f"gRPC {error.code().name}: {error.details()}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
