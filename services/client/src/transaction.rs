use crate::keychain::public_key;
use crate::pmwallet_proto::Transaction;
use ring::digest::{SHA256, digest};
use ring::signature::Ed25519KeyPair;
use std::collections::HashSet;
use std::fmt::Write;
use std::io;

pub fn address(key: &Ed25519KeyPair) -> Vec<u8> {
    digest(&SHA256, public_key(key)).as_ref().to_vec()
}

pub fn hex(bytes: &[u8]) -> String {
    let mut encoded = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        write!(&mut encoded, "{byte:02x}").expect("writing to a String cannot fail");
    }
    encoded
}

pub fn sign_transaction(
    mut transaction: Transaction,
    key: &Ed25519KeyPair,
    recipient: &str,
    amount: u64,
) -> io::Result<Transaction> {
    if transaction.inputs.is_empty() {
        return Err(invalid_transaction("transaction has no inputs"));
    }
    let mut outpoints = HashSet::new();
    for input in &transaction.inputs {
        if input.public_key != public_key(key) || !input.signature.is_empty() {
            return Err(invalid_transaction(
                "expected unsigned inputs for this wallet",
            ));
        }
        if input.previous_tx_id.len() != 32
            || !outpoints.insert((&input.previous_tx_id, input.output_index))
        {
            return Err(invalid_transaction("invalid or duplicate input reference"));
        }
    }

    let sender = hex(&address(key));
    let mut recipient_amount = 0u64;
    for output in &transaction.outputs {
        if output.amount == 0 || (output.recipient != recipient && output.recipient != sender) {
            return Err(invalid_transaction("unexpected transaction output"));
        }
        if output.recipient == recipient {
            recipient_amount = recipient_amount
                .checked_add(output.amount)
                .ok_or_else(|| invalid_transaction("recipient amount overflow"))?;
        }
    }
    // A transfer to this wallet can include change at the same address.
    if recipient_amount < amount || (recipient != sender && recipient_amount != amount) {
        return Err(invalid_transaction(
            "recipient amount differs from requested amount",
        ));
    }

    let signature = key.sign(signing_bytes(&transaction).as_bytes());
    for input in &mut transaction.inputs {
        input.signature = signature.as_ref().to_vec();
    }
    Ok(transaction)
}

fn signing_bytes(transaction: &Transaction) -> String {
    // Match Core's compact JSON with sorted fields. Validated addresses are hex.
    let inputs: Vec<_> = transaction
        .inputs
        .iter()
        .map(|input| {
            format!(
                r#"{{"output_index":{},"previous_tx_id":"{}","public_key":"{}"}}"#,
                input.output_index,
                hex(&input.previous_tx_id),
                hex(&input.public_key),
            )
        })
        .collect();
    let outputs: Vec<_> = transaction
        .outputs
        .iter()
        .map(|output| {
            format!(
                r#"{{"amount":{},"recipient":"{}"}}"#,
                output.amount, output.recipient
            )
        })
        .collect();
    format!(
        r#"{{"inputs":[{}],"outputs":[{}]}}"#,
        inputs.join(","),
        outputs.join(",")
    )
}

fn invalid_transaction(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}
