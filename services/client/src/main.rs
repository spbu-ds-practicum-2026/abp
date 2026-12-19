mod api;
mod keychain;
mod transaction;
mod tui;

<<<<<<< Updated upstream
use api::{ClientError, NodeClient, recipient_address};
use clap::{Parser, Subcommand};
use keychain::{KeychainStore, prompt_password, public_key};
use std::io;
use std::path::PathBuf;
use transaction::{address, hex};
=======
/*
pm-wallet --help
syntax: pm-wallet <command> [params]
avaliable commands:
- create_wallet <filepath> -> public_key / error
filepath - path to a private key being created
returns wallet public id
- get_balance [id] -> amount / error
returns wallet amount or error
- get_public_key -> public_key / error
returns wallet public key
- send <recipient_address> <amount> -> txId / error
recipient_address - hex SHA-256 hash of the recipient's public key
amount - amount to send
returns transaction id or error
- status <txid> -> transaction_status (enum)
txid - transaction id to check status
returns status of transaction
*/


use clap::{Parser, Subcommand};
use std::error::Error;
use std::io;
use std::path::PathBuf;

mod keychain;
mod transaction;

use keychain::{KeychainStore, public_key};
use transaction::{address, hex, sign_transaction};
<<<<<<< Updated upstream
>>>>>>> Stashed changes
=======
>>>>>>> Stashed changes

pub mod pmwallet_proto {
    tonic::include_proto!("pmwallet.v1");
}

#[derive(Debug, Parser)]
#[command(name = "pm-wallet", about = "Command line interface for pm-wallet")]
struct Cli {
<<<<<<< Updated upstream
<<<<<<< Updated upstream
    /// Node gRPC address, in priority order when repeated
    #[arg(long = "node", value_name = "endpoint", global = true)]
    nodes: Vec<String>,

    /// Wallet key file used for signing and balance lookups
    #[arg(long, default_value = "wallet.key", global = true)]
    wallet: PathBuf,
=======
=======
>>>>>>> Stashed changes
    /// Node endpoint for balance, send, and status
    #[arg(long = "node", value_name = "endpoint")]
    node_endpoint: Option<String>,

    /// Wallet key file for balance, public key, and send
    #[arg(long, value_name = "filepath", default_value = "wallet.key", global = true)]
    key_file: PathBuf,
<<<<<<< Updated upstream
>>>>>>> Stashed changes
=======
>>>>>>> Stashed changes

    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
#[command(rename_all = "snake_case")]
enum Command {
    /// Open the interactive client setup
    Tui,

    /// Create a wallet and print its address
    CreateWallet {
        filepath: PathBuf,
    },

    /// Get the wallet balance
    GetBalance,

    /// Get the wallet's public key
    GetPublicKey,

    /// Send coins to an address and print the transaction ID
    Send {
<<<<<<< Updated upstream
<<<<<<< Updated upstream
        #[arg(value_name = "address")]
        recipient: String,
=======
        /// Recipient's address (hex SHA-256 of their public key)
        #[arg(value_name = "recipient_address")]
        recipient_address: String,
>>>>>>> Stashed changes
=======
        /// Recipient's address (hex SHA-256 of their public key)
        #[arg(value_name = "recipient_address")]
        recipient_address: String,
>>>>>>> Stashed changes

        #[arg(value_parser = clap::value_parser!(u64).range(1..))]
        amount: u64,
        #[arg(long = "save-signed")]
        save_signed: Option<PathBuf>,
    },
    SubmitSigned {
        filepath: PathBuf,
    },

    /// Get the status of a transaction
    Status {
        txid: String,
    },
}

<<<<<<< Updated upstream
<<<<<<< Updated upstream
async fn handle_command(cli: Cli) -> Result<(), ClientError> {
    let client = NodeClient {
        nodes: cli.nodes,
        report_failures: true,
    };
    let store = KeychainStore::new(cli.wallet.clone());
    match cli.command {
        Command::Tui => tui::run(client.nodes, cli.wallet).await?,
        Command::CreateWallet { filepath } => {
            let password = prompt_password("Wallet password: ")?;
            let confirmation = prompt_password("Confirm password: ")?;
            if password != confirmation {
                return Err(io::Error::new(io::ErrorKind::InvalidInput, "passwords differ").into());
            }
            let key = KeychainStore::new(filepath).create_key(&password)?;
            println!("{}", hex(&address(&key)));
        }
        Command::GetPublicKey => {
            let key = store.read_key(&prompt_password("Wallet password: ")?)?;
            println!("{}", hex(public_key(&key)));
        }
        Command::GetBalance => {
            let key = store.read_key(&prompt_password("Wallet password: ")?)?;
            let (response, _) = client.balance(&key).await?;
            println!(
                "balance: {}, height: {}",
                response.balance, response.block_height
            );
        }
        Command::Send {
            recipient,
            amount,
            save_signed,
        } => {
            let recipient = recipient_address(&recipient)?;
            let key = store.read_key(&prompt_password("Wallet password: ")?)?;
            println!(
                "{}",
                client
                    .send_with_saved(&key, &recipient, amount, save_signed.as_deref())
                    .await?
            );
        }
        Command::SubmitSigned { filepath } => println!("{}", client.submit_saved(&filepath).await?),
        Command::Status { txid } => {
            let response = client.status(txid).await?;
            println!(
                "tx status: {}, tx confirmations: {}",
                response.status, response.confirmations
            );
=======
#[tokio::main]
async fn main() {
    if let Err(err) = handle_command(Cli::parse()).await {
        eprintln!("error: {err}");
        std::process::exit(1);
    }
}

async fn handle_command(cli: Cli) -> Result<(), Box<dyn Error>> {
    let store = KeychainStore::new(cli.key_file);
    match cli.command {
        Command::CreateWallet { filepath } => {
=======
#[tokio::main]
async fn main() {
    if let Err(err) = handle_command(Cli::parse()).await {
        eprintln!("error: {err}");
        std::process::exit(1);
    }
}

async fn handle_command(cli: Cli) -> Result<(), Box<dyn Error>> {
    let store = KeychainStore::new(cli.key_file);
    match cli.command {
        Command::CreateWallet { filepath } => {
>>>>>>> Stashed changes
            let key = KeychainStore::new(filepath).create_key()?;
            println!("public key: {}", hex(public_key(&key)));
            println!("address: {}", hex(&address(&key)));
        }

        Command::GetBalance => {
            let key = store.read_key()?;
            let mut service = create_node_connection(cli.node_endpoint).await?;
            let res = service.get_balance(
                GetBalanceRequest {
                    address: address(&key)
                }
            ).await?.into_inner();
            println!("balance: {}", res.balance);
        }

        Command::GetPublicKey => {
            let key = store.read_key()?;
            println!("{}", hex(public_key(&key)));
        }

        Command::Send { recipient_address, amount } => {
            if recipient_address.len() != 64 || !recipient_address.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                return Err("recipient address must be a 32-byte hex string".into());
            }
            if amount == 0 {
                return Err("amount must be positive".into());
            }
            let recipient_address = recipient_address.to_ascii_lowercase();
            let key = store.read_key()?;
            let mut service = create_node_connection(cli.node_endpoint).await?;
            let prep_tx_res = service.prepare_transaction(
                PrepareTransactionRequest {
                    sender_public_key: public_key(&key).to_vec(),
                    recipient_address: recipient_address.clone(),
                    amount
                }
            ).await?.into_inner();

            let transaction = prep_tx_res.unsigned_transaction.ok_or_else(|| {
                io::Error::new(io::ErrorKind::InvalidData, "node did not return an unsigned transaction")
            })?;
            let signed_transaction = sign_transaction(transaction, &key, &recipient_address, amount)?;
            let subm_tx_res = service.submit_transaction(
                SubmitTransactionRequest {
                    signed_transaction: Some(signed_transaction)
                }
            ).await?.into_inner();

            println!("{}", subm_tx_res.tx_id);
        }

        Command::Status { txid } => {
            let mut service = create_node_connection(cli.node_endpoint).await?;
            let res = service.get_transaction_status(
                GetTransactionStatusRequest {
                    tx_id: txid
                }
            ).await?.into_inner();
            println!("tx status: {}, tx confirmations: {}", res.status, res.confirmations);
>>>>>>> Stashed changes
        }
    }

    Ok(())
}

<<<<<<< Updated upstream
<<<<<<< Updated upstream
#[tokio::main]
async fn main() {
    if let Err(error) = handle_command(Cli::parse()).await {
        eprintln!("error: {error}");
        std::process::exit(1);
    }
=======
=======
>>>>>>> Stashed changes

async fn create_node_connection(
    endpoint: Option<String>
) -> Result<NodeServiceClient<Channel>, Box<dyn Error>> {
    let endpoint = endpoint.ok_or("--node is required for this command")?;
    Ok(NodeServiceClient::connect(endpoint.clone()).await
        .map_err(|err| format!("could not connect to node at {endpoint}: {err}"))?)
<<<<<<< Updated upstream
>>>>>>> Stashed changes
=======
>>>>>>> Stashed changes
}
