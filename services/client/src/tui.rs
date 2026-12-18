mod motion;
mod view;

use crate::api::{ClientError, NodeClient, recipient_address};
use crate::keychain::KeychainStore;
use crate::pmwallet_proto::{GetBalanceResponse, GetTransactionStatusResponse};
use crate::transaction::{address, hex};
use ratatui::crossterm::{
    event::{
        self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode, KeyEvent, KeyEventKind,
        KeyModifiers,
    },
    execute,
};
use ring::signature::Ed25519KeyPair;
use std::{
    io,
    io::IsTerminal,
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::task::JoinHandle;
use zeroize::Zeroizing;

const REFRESH_INTERVAL: Duration = Duration::from_secs(1);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Pane {
    Wallet,
    Send,
    Activity,
    Nodes,
}

enum Update {
    Wallet(Ed25519KeyPair),
    Sent(String),
}

struct Snapshot {
    balance: Option<Result<GetBalanceResponse, ClientError>>,
    status: Option<Result<GetTransactionStatusResponse, ClientError>>,
}

struct App {
    motion: bool,
    nodes: Vec<String>,
    active_node: usize,
    selected_node: usize,
    node_input: String,
    path: PathBuf,
    new_wallet: bool,
    key: Option<Arc<Ed25519KeyPair>>,
    address: String,
    balance: Option<GetBalanceResponse>,
    balance_error: Option<String>,
    focus: Pane,
    field: usize,
    password: Zeroizing<String>,
    confirmation: Zeroizing<String>,
    recipient: String,
    amount: String,
    review: Option<(String, u64)>,
    search: String,
    status: Option<GetTransactionStatusResponse>,
    status_error: Option<String>,
    watched_tx: Option<String>,
    last_tx: Option<String>,
    notice: Option<(String, bool)>,
    job: Option<(&'static str, JoinHandle<Result<Update, ClientError>>)>,
    live_job: Option<JoinHandle<Snapshot>>,
    next_refresh: Instant,
}

pub async fn run(mut nodes: Vec<String>, path: PathBuf) -> Result<(), ClientError> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err(io::Error::other("the wallet TUI requires an interactive terminal").into());
    }
    if nodes.is_empty() {
        nodes.push("http://127.0.0.1:5051".into());
    }
    let wallet = KeychainStore::new(path.clone());
    let mut app = App {
        motion: true,
        nodes,
        active_node: 0,
        selected_node: 0,
        node_input: String::new(),
        path,
        new_wallet: wallet.empty()?,
        key: None,
        address: String::new(),
        balance: None,
        balance_error: None,
        focus: Pane::Wallet,
        field: 0,
        password: Zeroizing::default(),
        confirmation: Zeroizing::default(),
        recipient: String::new(),
        amount: String::new(),
        review: None,
        search: String::new(),
        status: None,
        status_error: None,
        watched_tx: None,
        last_tx: None,
        notice: None,
        job: None,
        live_job: None,
        next_refresh: Instant::now(),
    };
    let mut terminal = ratatui::try_init()?;
    let result = async {
        execute!(io::stdout(), EnableBracketedPaste)?;
        let started = Instant::now();
        let mut last_frame = None;
        let mut motion = motion::Motion::new();
        let mut redraw = true;
        loop {
            if app.finish_job().await {
                redraw = true;
            }
            let live_changed = app.finish_refresh().await;
            redraw |= app.start_refresh() || live_changed;
            let effects = motion.sample(&app, Instant::now(), started);
            if redraw || Some(effects) != last_frame {
                terminal.draw(|frame| view::render(frame, &app, effects))?;
                last_frame = Some(effects);
                redraw = false;
            }
            if event::poll(Duration::from_millis(if app.motion { 20 } else { 45 }))? {
                redraw = true;
                match event::read()? {
                    Event::Key(key) if key.kind == KeyEventKind::Press => {
                        if app.handle_key(key) {
                            return Ok(());
                        }
                    }
                    Event::Paste(value)
                        if app.job.is_none()
                            && app.review.is_none()
                            && (app.focus != Pane::Wallet || app.key.is_some()) =>
                    {
                        app.insert(value.trim());
                    }
                    _ => {}
                }
            }
        }
    }
    .await;
    let input_result = execute!(io::stdout(), DisableBracketedPaste);
    let restore_result = ratatui::try_restore();
    result.and(input_result).and(restore_result)?;
    Ok(())
}

impl App {
    fn handle_key(&mut self, key: KeyEvent) -> bool {
        if key.code == KeyCode::F(9) {
            self.motion = !self.motion;
            return false;
        }
        if self.job.is_some() {
            return false;
        }
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        if key.code == KeyCode::F(10) || (ctrl && matches!(key.code, KeyCode::Char('q' | 'c'))) {
            return true;
        }
        if self.review.is_some() {
            match key.code {
                KeyCode::Enter => self.submit_transfer(),
                KeyCode::Esc => {
                    self.review = None;
                }
                _ => {}
            }
            return false;
        }

        match key.code {
            KeyCode::F(1) => self.focus_panel(Pane::Wallet),
            KeyCode::F(2) => self.focus_panel(Pane::Send),
            KeyCode::F(3) => self.focus_panel(Pane::Activity),
            KeyCode::F(4) => self.focus_panel(Pane::Nodes),
            KeyCode::F(5) => self.refresh_now(),
            KeyCode::Esc if self.focus != Pane::Wallet => self.focus_panel(Pane::Wallet),
            KeyCode::Tab | KeyCode::BackTab => self.field ^= 1,
            KeyCode::Up if self.focus == Pane::Nodes && self.field == 0 => {
                self.selected_node = self.selected_node.saturating_sub(1);
            }
            KeyCode::Down if self.focus == Pane::Nodes && self.field == 0 => {
                self.selected_node = (self.selected_node + 1).min(self.nodes.len() - 1);
            }
            KeyCode::Enter => match self.focus {
                Pane::Wallet if self.key.is_none() => self.unlock(),
                Pane::Wallet => self.refresh_now(),
                Pane::Send => self.review_transfer(),
                Pane::Activity => self.lookup(),
                Pane::Nodes if self.field == 0 => self.select_node(self.selected_node),
                Pane::Nodes => self.add_node(),
            },
            KeyCode::Backspace => {
                if self.input().and_then(String::pop).is_some() {
                    self.stop_watching_on_edit();
                }
            }
            KeyCode::Char(ch) if !ctrl && !key.modifiers.contains(KeyModifiers::ALT) => {
                self.insert(ch.encode_utf8(&mut [0; 4]));
            }
            _ => {}
        }
        false
    }

    fn focus_panel(&mut self, pane: Pane) {
        if self.focus == Pane::Wallet && pane != Pane::Wallet {
            self.password = Zeroizing::default();
            self.confirmation = Zeroizing::default();
        }
        self.focus = pane;
        self.field = 0;
        self.notice = None;
        if pane == Pane::Nodes {
            self.selected_node = self.active_node;
        }
    }

    fn input(&mut self) -> Option<&mut String> {
        match self.focus {
            Pane::Wallet if self.key.is_none() && self.new_wallet && self.field == 1 => {
                Some(&mut self.confirmation)
            }
            Pane::Wallet if self.key.is_none() => Some(&mut self.password),
            Pane::Send if self.key.is_none() => None,
            Pane::Send if self.field == 0 => Some(&mut self.recipient),
            Pane::Send => Some(&mut self.amount),
            Pane::Activity => Some(&mut self.search),
            Pane::Nodes if self.field == 1 => Some(&mut self.node_input),
            Pane::Wallet | Pane::Nodes => None,
        }
    }

    fn insert(&mut self, text: &str) {
        if let Some(input) = self.input() {
            input.extend(
                text.chars()
                    .filter(|ch| !ch.is_control())
                    .take(512_usize.saturating_sub(input.chars().count())),
            );
            self.stop_watching_on_edit();
        }
    }

    fn stop_watching_on_edit(&mut self) {
        if self.focus == Pane::Activity && self.watched_tx.take().is_some() {
            self.status = None;
            self.status_error = None;
            self.refresh_now();
        }
    }

    fn add_node(&mut self) {
        let endpoint = self.node_input.trim();
        let endpoint = if endpoint.contains("://") {
            endpoint.to_owned()
        } else {
            format!("http://{endpoint}")
        };
        let valid = endpoint
            .parse::<tonic::codegen::http::Uri>()
            .is_ok_and(|uri| {
                matches!(uri.scheme_str(), Some("http" | "https"))
                    && uri.authority().is_some_and(|authority| {
                        !authority.as_str().contains('@') && !authority.host().is_empty()
                    })
                    && matches!(uri.path(), "" | "/")
                    && uri.query().is_none()
                    && !endpoint.contains('#')
            });
        if !valid {
            self.notice = Some(("Enter a gRPC address such as 127.0.0.1:5051.".into(), true));
            return;
        }
        let endpoint = endpoint.trim_end_matches('/');
        let index = self
            .nodes
            .iter()
            .position(|node| node.trim_end_matches('/') == endpoint)
            .unwrap_or_else(|| {
                self.nodes.push(endpoint.to_owned());
                self.nodes.len() - 1
            });
        self.node_input.clear();
        self.field = 0;
        self.select_node(index);
    }

    fn select_node(&mut self, index: usize) {
        self.active_node = index;
        self.selected_node = index;
        self.balance = None;
        self.balance_error = None;
        self.status = None;
        self.status_error = None;
        self.notice = None;
        self.refresh_now();
    }

    fn selected_client(&self) -> NodeClient {
        NodeClient {
            nodes: vec![self.nodes[self.active_node].clone()],
            report_failures: false,
        }
    }

    fn unlock(&mut self) {
        if self.password.is_empty() {
            self.notice = Some(("Enter your wallet password.".into(), true));
            return;
        }
        if self.new_wallet && *self.password != *self.confirmation {
            self.notice = Some(("The passwords differ.".into(), true));
            return;
        }
        self.confirmation = Zeroizing::default();
        let password = std::mem::take(&mut self.password);
        let create = self.new_wallet;
        let wallet = KeychainStore::new(self.path.clone());
        self.job = Some((
            "Opening wallet…",
            tokio::task::spawn_blocking(move || {
                let key = if create {
                    wallet.create_key(&password)?
                } else {
                    wallet.read_key(&password)?
                };
                Ok(Update::Wallet(key))
            }),
        ));
    }

    fn refresh_now(&mut self) {
        if let Some(job) = self.live_job.take() {
            job.abort();
        }
        self.next_refresh = Instant::now();
    }

    fn start_refresh(&mut self) -> bool {
        if self.live_job.is_some()
            || Instant::now() < self.next_refresh
            || (self.key.is_none() && self.watched_tx.is_none())
        {
            return false;
        }
        let client = self.selected_client();
        let key = self.key.clone();
        let watched_tx = self.watched_tx.clone();
        self.next_refresh = Instant::now() + REFRESH_INTERVAL;
        self.live_job = Some(tokio::spawn(async move {
            let (balance, status) = tokio::join!(
                async {
                    match key {
                        Some(key) => Some(client.balance(&key).await.map(|(balance, _)| balance)),
                        None => None,
                    }
                },
                async {
                    match watched_tx {
                        Some(txid) => Some(client.status(txid).await),
                        None => None,
                    }
                },
            );
            Snapshot { balance, status }
        }));
        true
    }

    async fn finish_refresh(&mut self) -> bool {
        if !self.live_job.as_ref().is_some_and(JoinHandle::is_finished) {
            return false;
        }
        match self.live_job.take().unwrap().await {
            Ok(snapshot) => {
                if let Some(balance) = snapshot.balance {
                    match balance {
                        Ok(value) => {
                            self.balance = Some(value);
                            self.balance_error = None;
                        }
                        Err(error) => {
                            self.balance = None;
                            self.balance_error = Some(error.to_string());
                        }
                    }
                }
                if let Some(status) = snapshot.status {
                    match status {
                        Ok(value) => {
                            self.status = Some(value);
                            self.status_error = None;
                        }
                        Err(error) => {
                            self.status = None;
                            self.status_error = Some(error.to_string());
                        }
                    }
                }
            }
            Err(error) => self.notice = Some((error.to_string(), true)),
        }
        true
    }

    fn review_transfer(&mut self) {
        if self.key.is_none() {
            self.notice = Some(("Unlock your wallet to send a transfer.".into(), true));
            return;
        }
        match (
            recipient_address(self.recipient.trim()),
            self.amount.trim().parse::<u64>(),
        ) {
            (Ok(recipient), Ok(amount @ 1..)) => {
                self.review = Some((recipient, amount));
                self.notice = None;
            }
            (Err(error), _) => self.notice = Some((error.to_string(), true)),
            _ => self.notice = Some(("Enter a positive whole number of coins.".into(), true)),
        }
    }

    fn submit_transfer(&mut self) {
        let Some((recipient, amount)) = self.review.take() else {
            return;
        };
        let Some(key) = self.key.clone() else { return };
        let client = self.selected_client();
        self.job = Some((
            "Preparing and submitting transfer…",
            tokio::spawn(
                async move { Ok(Update::Sent(client.send(&key, &recipient, amount).await?)) },
            ),
        ));
    }

    fn lookup(&mut self) {
        let txid = self.search.trim().to_ascii_lowercase();
        if txid.len() != 64 || !txid.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            self.notice = Some(("Enter a 64-digit hexadecimal transaction ID.".into(), true));
            return;
        }
        self.notice = None;
        self.watch(txid);
    }

    fn watch(&mut self, txid: String) {
        self.watched_tx = Some(txid);
        self.status = None;
        self.status_error = None;
        self.refresh_now();
    }

    async fn finish_job(&mut self) -> bool {
        if !self.job.as_ref().is_some_and(|(_, job)| job.is_finished()) {
            return false;
        }
        let (_, job) = self.job.take().unwrap();
        self.notice = None;
        match job.await {
            Ok(Ok(Update::Wallet(key))) => {
                self.address = hex(&address(&key));
                self.key = Some(Arc::new(key));
                self.refresh_now();
            }
            Ok(Ok(Update::Sent(txid))) => {
                self.last_tx = Some(txid.clone());
                self.search = txid.clone();
                self.amount.clear();
                self.focus_panel(Pane::Activity);
                self.watch(txid);
                self.notice = Some((
                    "Transfer submitted. Watching for confirmations.".into(),
                    false,
                ));
            }
            Ok(Err(error)) => self.notice = Some((error.to_string(), true)),
            Err(error) => self.notice = Some((error.to_string(), true)),
        }
        true
    }
}
