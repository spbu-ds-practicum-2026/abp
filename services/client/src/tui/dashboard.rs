use crate::{
    api::{ClientError, NodeClient, recipient_address},
    keychain::KeychainStore,
    pmwallet_proto::{
        GetBalanceRequest, GetBalanceResponse, GetMiningProgressRequest, GetMiningProgressResponse,
        GetNodeStatsRequest, GetNodeStatsResponse, ListBlocksRequest, ListBlocksResponse,
        ListTransactionsRequest, ListTransactionsResponse, node_service_client::NodeServiceClient,
    },
};
use std::{
    collections::VecDeque,
    io,
    path::PathBuf,
    time::{Duration, Instant},
};
use tokio::task::JoinHandle;
use zeroize::Zeroizing;

const PAGE_SIZE: u32 = 50;
const REFRESH: Duration = Duration::from_secs(2);

pub(super) struct Dashboard {
    pub stats: Option<Result<GetNodeStatsResponse, String>>,
    pub cpu_samples: VecDeque<f64>,
    pub history: Option<Result<ListTransactionsResponse, String>>,
    pub progress: Option<Result<GetMiningProgressResponse, String>>,
    pub blocks: Option<Result<ListBlocksResponse, String>>,
    pub blockchain: bool,
    pub transactions: bool,
    pub mining: bool,
    pub offset: u32,
    pub cursor: usize,
    pub submitted: Option<Result<String, String>>,
    stats_job: Option<JoinHandle<Result<GetNodeStatsResponse, ClientError>>>,
    history_job: Option<JoinHandle<Result<ListTransactionsResponse, ClientError>>>,
    progress_job: Option<JoinHandle<Result<GetMiningProgressResponse, ClientError>>>,
    blocks_job: Option<JoinHandle<Result<ListBlocksResponse, ClientError>>>,
    next_progress: Instant,
    next_blocks: Instant,
    pub block_offset: u64,
    send_job: Option<JoinHandle<Result<String, ClientError>>>,
    next_stats: Instant,
    next_history: Instant,
    wallet_path: Option<PathBuf>,
    wallet_address: Option<Vec<u8>>,
    pub wallet_balance: Option<Result<GetBalanceResponse, String>>,
    wallet_job: Option<JoinHandle<Result<Vec<u8>, ClientError>>>,
    balance_job: Option<JoinHandle<Result<GetBalanceResponse, ClientError>>>,
    next_balance: Instant,
}

impl Dashboard {
    pub fn new() -> Self {
        Self {
            stats: None,
            history: None,
            progress: None,
            blocks: None,
            blockchain: true,
            transactions: false,
            mining: true,
            cpu_samples: VecDeque::with_capacity(32),
            offset: 0,
            cursor: 0,
            submitted: None,
            stats_job: None,
            history_job: None,
            progress_job: None,
            blocks_job: None,
            next_progress: Instant::now(),
            next_blocks: Instant::now(),
            block_offset: 0,
            send_job: None,
            next_stats: Instant::now(),
            next_history: Instant::now(),
            wallet_path: None,
            wallet_address: None,
            wallet_balance: None,
            wallet_job: None,
            balance_job: None,
            next_balance: Instant::now(),
        }
    }

    pub fn invalidate(&mut self) {
        if let Some(job) = self.stats_job.take() {
            job.abort();
        }
        self.stats = None;
        self.cpu_samples.clear();
        if let Some(job) = self.progress_job.take() {
            job.abort();
        }
        if let Some(job) = self.blocks_job.take() {
            job.abort();
        }
        self.progress = None;
        self.blocks = None;
        self.next_progress = Instant::now();
        self.next_blocks = Instant::now();
        if let Some(job) = self.balance_job.take() {
            job.abort();
        }
        self.wallet_balance = None;
        self.next_balance = Instant::now();
        self.next_stats = Instant::now();
        self.offset = 0;
        self.reload_history();
    }

    pub fn select_wallet(&mut self, path: Option<&PathBuf>) {
        if self.wallet_path.as_ref() == path {
            return;
        }
        if let Some(job) = self.wallet_job.take() {
            job.abort();
        }
        if let Some(job) = self.balance_job.take() {
            job.abort();
        }
        self.wallet_path = path.cloned();
        self.wallet_address = None;
        self.wallet_balance = None;
        self.next_balance = Instant::now();
    }

    pub fn unlock_wallet(&mut self, path: PathBuf, password: String) {
        self.wallet_balance = None;
        self.wallet_address = None;
        self.next_balance = Instant::now();
        self.wallet_job = Some(tokio::spawn(async move {
            tokio::task::spawn_blocking(move || {
                let key = KeychainStore::new(path).read_key(&password)?;
                Ok(crate::transaction::address(&key))
            })
            .await?
        }));
    }

    fn reload_history(&mut self) {
        if let Some(job) = self.history_job.take() {
            job.abort();
        }
        self.next_history = Instant::now();
        self.history = None;
        self.cursor = 0;
    }

    pub fn toggle_transactions(&mut self) {
        self.transactions = !self.transactions;
        if self.transactions {
            self.blockchain = false;
            self.reload_history();
        }
    }

    pub fn toggle_mining(&mut self) {
        self.mining = !self.mining;
    }

    pub fn toggle_blockchain(&mut self) {
        self.blockchain = !self.blockchain;
        if self.blockchain {
            self.transactions = false;
        }
        self.next_blocks = Instant::now();
    }

    pub fn page_blocks(&mut self, forward: bool) {
        self.block_offset = if forward {
            self.block_offset.saturating_add(20)
        } else {
            self.block_offset.saturating_sub(20)
        };
        self.next_blocks = Instant::now();
        self.blocks = None;
        if let Some(job) = self.blocks_job.take() {
            job.abort();
        }
    }

    pub fn change_page(&mut self, forward: bool) {
        if forward {
            if !self
                .history
                .as_ref()
                .and_then(|value| value.as_ref().ok())
                .is_some_and(|page| page.has_more)
            {
                return;
            }
            self.offset = self.offset.saturating_add(PAGE_SIZE);
        } else if self.offset > 0 {
            self.offset = self.offset.saturating_sub(PAGE_SIZE);
        } else {
            return;
        }
        self.reload_history();
    }

    pub fn move_cursor(&mut self, down: bool) {
        if down {
            let count = self
                .history
                .as_ref()
                .and_then(|result| result.as_ref().ok())
                .map_or(0, |page| page.transactions.len());
            self.cursor = (self.cursor + 1).min(count.saturating_sub(1));
        } else {
            self.cursor = self.cursor.saturating_sub(1);
        }
    }

    pub fn is_sending(&self) -> bool {
        self.send_job.is_some()
    }

    pub fn wallet_address(&self) -> Option<&[u8]> {
        self.wallet_address.as_deref()
    }

    pub fn wallet_unlocking(&self) -> bool {
        self.wallet_job.is_some()
    }

    pub fn send(
        &mut self,
        endpoint: String,
        path: PathBuf,
        form: &mut TransferForm,
    ) -> Result<(), &'static str> {
        let recipient = recipient_address(form.recipient.trim())
            .map_err(|_| "Enter a 64-digit hexadecimal recipient address.")?;
        let amount = form
            .amount
            .trim()
            .parse::<u64>()
            .ok()
            .filter(|amount| *amount > 0)
            .ok_or("Enter a positive amount.")?;
        if form.password.is_empty() {
            return Err("Enter the wallet password.");
        }
        let password = std::mem::take(&mut form.password);
        self.submitted = None;
        self.send_job = Some(tokio::spawn(async move {
            let key =
                tokio::task::spawn_blocking(move || KeychainStore::new(path).read_key(&password))
                    .await??;
            NodeClient {
                nodes: vec![endpoint],
                report_failures: false,
            }
            .send(&key, &recipient, amount)
            .await
        }));
        Ok(())
    }

    pub async fn update(&mut self, endpoint: Option<&str>, visible: bool) -> bool {
        let mut changed = false;
        if self
            .wallet_job
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            match finish(self.wallet_job.take().unwrap()).await {
                Ok(address) => {
                    self.wallet_address = Some(address);
                }
                Err(error) => {
                    self.wallet_balance = Some(Err(error));
                }
            }
            changed = true;
        }
        if self
            .balance_job
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            self.wallet_balance = Some(finish(self.balance_job.take().unwrap()).await);
            changed = true;
        }
        if self.send_job.as_ref().is_some_and(JoinHandle::is_finished) {
            self.submitted = Some(finish(self.send_job.take().unwrap()).await);
            self.offset = 0;
            self.reload_history();
            changed = true;
        }
        if self.stats_job.as_ref().is_some_and(JoinHandle::is_finished) {
            self.stats = Some(finish(self.stats_job.take().unwrap()).await);
            if let Some(Ok(stats)) = &self.stats
                && let Some(cpu) = stats.cpu_percent
            {
                if self.cpu_samples.len() == 32 {
                    self.cpu_samples.pop_front();
                }
                self.cpu_samples.push_back(cpu);
            }
            changed = true;
        }
        if self
            .progress_job
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            self.progress = Some(finish(self.progress_job.take().unwrap()).await);
            changed = true;
        }
        if self
            .blocks_job
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            self.blocks = Some(finish(self.blocks_job.take().unwrap()).await);
            changed = true;
        }
        if self
            .history_job
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            let page = finish(self.history_job.take().unwrap()).await;
            if let Ok(page) = &page {
                self.cursor = self.cursor.min(page.transactions.len().saturating_sub(1));
            }
            self.history = Some(page);
            changed = true;
        }
        let Some(endpoint) = endpoint.filter(|_| visible) else {
            return changed;
        };
        let now = Instant::now();
        if self.mining && self.progress_job.is_none() && now >= self.next_progress {
            self.next_progress = now + Duration::from_millis(500);
            let endpoint = endpoint.to_owned();
            self.progress_job = Some(tokio::spawn(async move {
                timed(async move {
                    let mut node = NodeServiceClient::connect(endpoint).await?;
                    Ok(node
                        .get_mining_progress(GetMiningProgressRequest {})
                        .await?
                        .into_inner())
                })
                .await
            }));
        }
        if self.blockchain && self.blocks_job.is_none() && now >= self.next_blocks {
            self.next_blocks = now + REFRESH;
            let endpoint = endpoint.to_owned();
            let offset = self.block_offset;
            self.blocks_job = Some(tokio::spawn(async move {
                timed(async move {
                    let mut node = NodeServiceClient::connect(endpoint).await?;
                    Ok(node
                        .list_blocks(ListBlocksRequest { offset, limit: 20 })
                        .await?
                        .into_inner())
                })
                .await
            }));
        }
        if self.stats_job.is_none() && now >= self.next_stats {
            self.next_stats = now + REFRESH;
            let endpoint = endpoint.to_owned();
            self.stats_job = Some(tokio::spawn(async move {
                timed(async move {
                    let mut node = NodeServiceClient::connect(endpoint).await?;
                    Ok(node
                        .get_node_stats(GetNodeStatsRequest {})
                        .await?
                        .into_inner())
                })
                .await
            }));
        }
        if self.balance_job.is_none() && self.wallet_address.is_some() && now >= self.next_balance {
            self.next_balance = now + REFRESH;
            let endpoint = endpoint.to_owned();
            let address = self.wallet_address.clone().unwrap();
            self.balance_job = Some(tokio::spawn(async move {
                timed(async move {
                    let mut node = NodeServiceClient::connect(endpoint).await?;
                    Ok(node
                        .get_balance(GetBalanceRequest { address })
                        .await?
                        .into_inner())
                })
                .await
            }));
        }
        if self.transactions && self.history_job.is_none() && now >= self.next_history {
            self.next_history = now + REFRESH;
            let endpoint = endpoint.to_owned();
            let offset = self.offset;
            self.history_job = Some(tokio::spawn(async move {
                timed(async move {
                    let mut node = NodeServiceClient::connect(endpoint).await?;
                    Ok(node
                        .list_transactions(ListTransactionsRequest {
                            offset,
                            limit: PAGE_SIZE,
                        })
                        .await?
                        .into_inner())
                })
                .await
            }));
        }
        changed
    }
}

async fn finish<T>(job: JoinHandle<Result<T, ClientError>>) -> Result<T, String> {
    job.await
        .map_err(|error| error.to_string())?
        .map_err(|error| error.to_string())
}

async fn timed<T>(
    operation: impl Future<Output = Result<T, ClientError>>,
) -> Result<T, ClientError> {
    tokio::time::timeout(REFRESH, operation)
        .await
        .map_err(|_| io::Error::other("Node request timed out"))?
}

#[derive(Default)]
pub(super) struct TransferForm {
    pub recipient: String,
    pub amount: String,
    pub password: Zeroizing<String>,
    pub field: usize,
    pub error: Option<&'static str>,
}

impl TransferForm {
    pub fn input(&mut self) -> &mut String {
        match self.field {
            0 => &mut self.recipient,
            1 => &mut self.amount,
            _ => &mut self.password,
        }
    }
}
