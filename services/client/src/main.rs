mod api;
mod keychain;
mod transaction;
mod tui;

use api::{ClientError, NodeClient, recipient_address};
use clap::{Parser, Subcommand};
use keychain::{KeychainStore, prompt_password, public_key};
use std::io;
use std::path::PathBuf;
use transaction::{address, hex};

pub mod pmwallet_proto {
    tonic::include_proto!("pmwallet.v1");
}

#[derive(Debug, Parser)]
#[command(name = "pm-wallet", about = "Command line interface for pm-wallet")]
struct Cli {
    /// Node gRPC address, in priority order when repeated
    #[arg(long = "node", value_name = "endpoint", global = true)]
    nodes: Vec<String>,

    /// Wallet key file used for signing and balance lookups
    #[arg(long, default_value = "wallet.key", global = true)]
    wallet: PathBuf,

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
        #[arg(value_name = "address")]
        recipient: String,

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
        }
    }

    Ok(())
}

#[tokio::main]
async fn main() {
    if let Err(error) = handle_command(Cli::parse()).await {
        eprintln!("error: {error}");
        std::process::exit(1);
    }
}
