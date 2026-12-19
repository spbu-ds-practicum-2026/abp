mod browser;
mod dashboard;
mod new_key;
mod ping;
mod view;

use crate::{api::ClientError, keychain::KeychainStore};
use new_key::NewKey;
use ping::PingChecks;
use ratatui::crossterm::{
    event::{
        self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode, KeyEvent, KeyEventKind,
        KeyModifiers,
    },
    execute,
};
use std::{
    io::{self, IsTerminal},
    path::PathBuf,
    time::{Duration, Instant},
};
use tokio::task::JoinHandle;
use tonic::codegen::http::Uri;
use zeroize::{Zeroize, Zeroizing};

use browser::Browser;
use dashboard::{Dashboard, TransferForm};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Screen {
    Main,
    Help,
    Setup,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Category {
    Nodes,
    Keys,
}

struct Choices<T> {
    entries: Vec<T>,
    cursor: usize,
    active: Option<usize>,
}

impl<T: PartialEq> Choices<T> {
    fn new(entries: Vec<T>) -> Self {
        let active = (!entries.is_empty()).then_some(0);
        Self {
            entries,
            cursor: 0,
            active,
        }
    }

    fn move_cursor(&mut self, down: bool) {
        self.cursor = if down {
            (self.cursor + 1).min(self.entries.len().saturating_sub(1))
        } else {
            self.cursor.saturating_sub(1)
        };
    }

    fn activate(&mut self) {
        if self.cursor < self.entries.len() {
            self.active = Some(self.cursor);
        }
    }

    fn highlight_or_add(&mut self, item: T) {
        self.cursor = self
            .entries
            .iter()
            .position(|entry| *entry == item)
            .unwrap_or_else(|| {
                self.entries.push(item);
                self.entries.len() - 1
            });
    }

    fn remove(&mut self) -> bool {
        if self.entries.is_empty() {
            return false;
        }
        self.entries.remove(self.cursor);
        self.active = self.active.and_then(|index| {
            if index < self.cursor {
                Some(index)
            } else if index > self.cursor {
                Some(index - 1)
            } else if self.entries.is_empty() {
                None
            } else {
                Some(self.cursor.min(self.entries.len() - 1))
            }
        });
        self.cursor = self.cursor.min(self.entries.len().saturating_sub(1));
        true
    }
}

#[derive(Default)]
struct NodeForm {
    host: String,
    port: String,
    edit_port: bool,
    error: Option<&'static str>,
}

impl NodeForm {
    fn input(&mut self) -> &mut String {
        if self.edit_port {
            &mut self.port
        } else {
            &mut self.host
        }
    }

    fn endpoint(&self) -> Result<String, &'static str> {
        let host = self.host.trim();
        let host = if host.contains("://") {
            host.to_owned()
        } else {
            format!("http://{host}")
        };
        let uri: Uri = host
            .parse()
            .map_err(|_| "Enter a hostname or IP address.")?;
        let authority = uri
            .authority()
            .filter(|authority| {
                !authority.host().is_empty() && authority.as_str() == authority.host()
            })
            .ok_or("Enter the address without a port.")?;
        if !matches!(uri.scheme_str(), Some("http" | "https"))
            || !matches!(uri.path(), "" | "/")
            || uri.query().is_some()
            || host.contains('#')
        {
            return Err("Enter a hostname, IP address or HTTPS host.");
        }
        let port = match self.port.trim() {
            "" => 5051,
            value => value
                .parse::<u16>()
                .ok()
                .filter(|port| *port > 0)
                .ok_or("Enter a port between 1 and 65535.")?,
        };
        Ok(format!(
            "{}://{authority}:{port}",
            uri.scheme_str().unwrap_or("http")
        ))
    }
}

enum Dialog {
    Node(NodeForm),
    File(Browser),
    NewKey(NewKey),
    Transfer(TransferForm),
    Wallet(WalletForm),
}

#[derive(Default)]
struct WalletForm {
    password: Zeroizing<String>,
    error: Option<String>,
}

struct App {
    screen: Screen,
    category: Category,
    category_focus: bool,
    nodes: Choices<String>,
    auto_node: bool,
    keys: Choices<PathBuf>,
    wallet_hint: PathBuf,
    notice: Option<&'static str>,
    dialog: Option<Dialog>,
    ping: PingChecks,
    generating: Option<JoinHandle<io::Result<PathBuf>>>,
    dashboard: Dashboard,
    animation_epoch: Instant,
}

pub async fn run(mut nodes: Vec<String>, path: PathBuf) -> Result<(), ClientError> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err(io::Error::other("the client TUI requires an interactive terminal").into());
    }
    if nodes.is_empty() {
        nodes.push("http://127.0.0.1:5051".into());
    }
    let mut app = App {
        screen: Screen::Main,
        category: Category::Nodes,
        category_focus: true,
        nodes: Choices::new(nodes),
        auto_node: true,
        keys: Choices::new(if path.is_file() {
            vec![path.canonicalize().unwrap_or_else(|_| path.clone())]
        } else {
            Vec::new()
        }),
        wallet_hint: path,
        notice: None,
        dialog: None,
        ping: PingChecks::new(),
        generating: None,
        dashboard: Dashboard::new(),
        animation_epoch: Instant::now(),
    };
    let mut terminal = ratatui::try_init()?;
    let result = async {
        execute!(io::stdout(), EnableBracketedPaste)?;
        let mut redraw = true;
        let mut last_animation = Instant::now();
        loop {
            let probes_changed = app.ping.update(&app.nodes.entries);
            let node_changed = app.select_fastest_node();
            let key_created = app.finish_key().await;
            let endpoint = app
                .nodes
                .active
                .and_then(|index| app.nodes.entries.get(index));
            let wallet = app
                .keys
                .active
                .and_then(|index| app.keys.entries.get(index));
            app.dashboard.select_wallet(wallet);
            let dashboard_changed = app
                .dashboard
                .update(endpoint.map(String::as_str), app.screen == Screen::Main)
                .await;
            let animate =
                app.screen == Screen::Main && (app.dashboard.mining || app.dashboard.blockchain);
            let animation_due = animate && last_animation.elapsed() >= Duration::from_millis(120);
            if redraw
                || probes_changed
                || node_changed
                || key_created
                || dashboard_changed
                || animation_due
            {
                terminal.draw(|frame| view::render(frame, &app))?;
                redraw = false;
                last_animation = Instant::now();
            }
            if !event::poll(Duration::from_millis(70))? {
                continue;
            }
            redraw = true;
            match event::read()? {
                Event::Key(key) if key.kind == KeyEventKind::Press => {
                    if app.handle_key(key) {
                        break Ok(());
                    }
                }
                Event::Paste(value) if app.generating.is_none() => {
                    let value = Zeroizing::new(value);
                    let input = match &mut app.dialog {
                        Some(Dialog::Node(form)) => Some(form.input()),
                        Some(Dialog::NewKey(form)) => Some(form.input()),
                        Some(Dialog::Transfer(form)) => Some(form.input()),
                        Some(Dialog::Wallet(form)) => Some(&mut *form.password),
                        _ => None,
                    };
                    if let Some(input) = input {
                        input.extend(
                            value
                                .chars()
                                .filter(|ch| !ch.is_control())
                                .take(512_usize.saturating_sub(input.chars().count())),
                        );
                    }
                }
                _ => {}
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
    fn select_fastest_node(&mut self) -> bool {
        if self.auto_node
            && !self.dashboard.is_sending()
            && let Some(index) = self.ping.fastest(&self.nodes.entries, self.nodes.active)
            && self.nodes.active != Some(index)
        {
            self.nodes.active = Some(index);
            self.dashboard.invalidate();
            return true;
        }
        false
    }

    fn handle_key(&mut self, key: KeyEvent) -> bool {
        if self.generating.is_some() || self.dashboard.is_sending() {
            return false;
        }
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        if key.code == KeyCode::F(10) || (ctrl && key.code == KeyCode::Char('c')) {
            return true;
        }
        if self.dialog.is_some() {
            self.handle_dialog(key);
            return false;
        }
        match key.code {
            KeyCode::F(1) => {
                self.screen = Screen::Help;
                self.notice = None;
            }
            KeyCode::F(2) => {
                self.screen = Screen::Setup;
                self.notice = None;
            }
            KeyCode::Esc if self.screen != Screen::Main => {
                self.screen = Screen::Main;
                self.notice = None;
            }
            KeyCode::Char('q') => return true,
            _ if self.screen == Screen::Setup => self.handle_setup(key.code),
            _ if self.screen == Screen::Main => self.handle_main(key.code),
            _ => {}
        }
        false
    }

    fn handle_main(&mut self, key: KeyCode) {
        self.notice = None;
        match key {
            KeyCode::Char('t') => self.dashboard.toggle_transactions(),
            KeyCode::Char('m') => self.dashboard.toggle_mining(),
            KeyCode::Char('b') => self.dashboard.toggle_blockchain(),
            KeyCode::PageDown if self.dashboard.blockchain => self.dashboard.page_blocks(true),
            KeyCode::PageUp if self.dashboard.blockchain => self.dashboard.page_blocks(false),
            KeyCode::Char('u') => {
                if self
                    .keys
                    .active
                    .and_then(|index| self.keys.entries.get(index))
                    .is_some()
                {
                    self.dialog = Some(Dialog::Wallet(WalletForm::default()));
                } else {
                    self.notice = Some("Select a key file in Setup first");
                }
            }
            KeyCode::Esc if self.dashboard.transactions => self.dashboard.toggle_transactions(),
            KeyCode::Up | KeyCode::Char('k') if self.dashboard.transactions => {
                self.dashboard.move_cursor(false)
            }
            KeyCode::Down | KeyCode::Char('j') if self.dashboard.transactions => {
                self.dashboard.move_cursor(true)
            }
            KeyCode::PageUp | KeyCode::Char('h') if self.dashboard.transactions => {
                self.dashboard.change_page(false)
            }
            KeyCode::PageDown | KeyCode::Char('l') if self.dashboard.transactions => {
                self.dashboard.change_page(true)
            }
            KeyCode::Char('n') if self.dashboard.transactions => {
                if self.nodes.active.is_none() {
                    self.notice = Some("Select a node in Setup first");
                } else if self.keys.active.is_none() {
                    self.notice = Some("Select a key file in Setup first");
                } else {
                    self.dialog = Some(Dialog::Transfer(TransferForm::default()));
                }
            }
            _ => {}
        }
    }

    fn handle_setup(&mut self, key: KeyCode) {
        self.notice = None;
        match key {
            KeyCode::Left | KeyCode::Char('h') => self.category_focus = true,
            KeyCode::Right | KeyCode::Char('l') => self.category_focus = false,
            KeyCode::Tab | KeyCode::BackTab => self.category_focus = !self.category_focus,
            KeyCode::Up | KeyCode::Char('k') if self.category_focus => {
                self.category = Category::Nodes
            }
            KeyCode::Down | KeyCode::Char('j') if self.category_focus => {
                self.category = Category::Keys
            }
            KeyCode::Up | KeyCode::Down | KeyCode::Char('j' | 'k') => {
                let down = matches!(key, KeyCode::Down | KeyCode::Char('j'));
                match self.category {
                    Category::Nodes => self.nodes.move_cursor(down),
                    Category::Keys => self.keys.move_cursor(down),
                }
            }
            KeyCode::Enter if self.category_focus => self.category_focus = false,
            KeyCode::Enter => match self.category {
                Category::Nodes if !self.nodes.entries.is_empty() => {
                    self.auto_node = false;
                    if self.nodes.active != Some(self.nodes.cursor) {
                        self.nodes.activate();
                        self.dashboard.invalidate();
                    }
                }
                Category::Nodes => {}
                Category::Keys => self.keys.activate(),
            },
            KeyCode::Char('a') if self.category == Category::Nodes => self.auto_node = true,
            KeyCode::Char('d') if !self.category_focus => {
                let removed = match self.category {
                    Category::Nodes => {
                        let removed = self.nodes.remove();
                        if removed {
                            self.ping.refresh_now(&self.nodes.entries);
                            self.dashboard.invalidate();
                        }
                        removed
                    }
                    Category::Keys => self.keys.remove(),
                };
                if removed {
                    self.notice = Some("Removed from the list");
                }
            }
            KeyCode::Char('n') => {
                self.category_focus = false;
                self.dialog = Some(match self.category {
                    Category::Nodes => Dialog::Node(NodeForm::default()),
                    Category::Keys => {
                        let path = self
                            .keys
                            .active
                            .and_then(|index| self.keys.entries.get(index))
                            .unwrap_or(&self.wallet_hint);
                        Dialog::File(Browser::new(path))
                    }
                });
            }
            _ => {}
        }
    }

    fn handle_dialog(&mut self, key: KeyEvent) {
        if key.code == KeyCode::Esc {
            self.dialog = match self.dialog.take() {
                Some(Dialog::NewKey(form)) => Some(Dialog::File(form.browser)),
                _ => None,
            };
            return;
        }
        if key.code == KeyCode::Char('n') && matches!(self.dialog, Some(Dialog::File(_))) {
            if let Some(Dialog::File(browser)) = self.dialog.take() {
                self.dialog = Some(Dialog::NewKey(NewKey::new(browser)));
            }
            return;
        }
        match self.dialog.as_mut() {
            Some(Dialog::Node(form)) => match key.code {
                KeyCode::Up => form.edit_port = false,
                KeyCode::Down => form.edit_port = true,
                KeyCode::Backspace => {
                    form.input().pop();
                }
                KeyCode::Char('u') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    form.input().clear()
                }
                KeyCode::Char(ch)
                    if !key
                        .modifiers
                        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT) =>
                {
                    let input = form.input();
                    if input.len() < 512 {
                        input.push(ch);
                    }
                }
                KeyCode::Enter if !form.edit_port => form.edit_port = true,
                KeyCode::Enter => match form.endpoint() {
                    Ok(endpoint) => {
                        self.nodes.highlight_or_add(endpoint);
                        if (!self.auto_node || self.nodes.active.is_none())
                            && self.nodes.active != Some(self.nodes.cursor)
                        {
                            self.nodes.activate();
                            self.dashboard.invalidate();
                        }
                        self.ping.refresh_now(&self.nodes.entries);
                        self.dialog = None;
                    }
                    Err(error) => form.error = Some(error),
                },
                _ => {}
            },
            Some(Dialog::File(browser)) => {
                if let Some(path) = browser.handle_key(key.code) {
                    self.keys.highlight_or_add(path);
                    self.keys.activate();
                    self.dialog = None;
                    self.notice = Some("Key file added and selected");
                }
            }
            Some(Dialog::NewKey(form)) => match key.code {
                KeyCode::Up => form.field = form.field.saturating_sub(1),
                KeyCode::Down => form.field = (form.field + 1).min(2),
                KeyCode::Backspace => {
                    form.input().pop();
                }
                KeyCode::Char('u') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    form.input().zeroize()
                }
                KeyCode::Char(ch)
                    if !key
                        .modifiers
                        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT) =>
                {
                    let input = form.input();
                    if input.len() < 512 {
                        input.push(ch);
                    }
                }
                KeyCode::Enter if form.field < 2 => form.field += 1,
                KeyCode::Enter => match form.path() {
                    Ok(path) => {
                        let password = std::mem::take(&mut form.password);
                        form.confirmation.zeroize();
                        form.error = None;
                        self.generating = Some(tokio::task::spawn_blocking(move || {
                            KeychainStore::new(path.clone()).create_new_key(&password)?;
                            Ok(path)
                        }));
                    }
                    Err(message) => form.error = Some(message.into()),
                },
                _ => {}
            },
            Some(Dialog::Transfer(form)) => match key.code {
                KeyCode::Up => form.field = form.field.saturating_sub(1),
                KeyCode::Down => form.field = (form.field + 1).min(2),
                KeyCode::Backspace => {
                    form.input().pop();
                }
                KeyCode::Char('u') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    form.input().zeroize()
                }
                KeyCode::Char(ch)
                    if !key
                        .modifiers
                        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT) =>
                {
                    let input = form.input();
                    if input.len() < 512 {
                        input.push(ch);
                    }
                }
                KeyCode::Enter if form.field < 2 => form.field += 1,
                KeyCode::Enter => {
                    let node = self
                        .nodes
                        .active
                        .and_then(|index| self.nodes.entries.get(index));
                    let wallet = self
                        .keys
                        .active
                        .and_then(|index| self.keys.entries.get(index));
                    if let (Some(node), Some(wallet)) = (node, wallet) {
                        match self.dashboard.send(node.clone(), wallet.clone(), form) {
                            Ok(()) => self.dialog = None,
                            Err(error) => form.error = Some(error),
                        }
                    }
                }
                _ => {}
            },
            Some(Dialog::Wallet(form)) => match key.code {
                KeyCode::Char(ch)
                    if !key
                        .modifiers
                        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT) =>
                {
                    form.password.push(ch)
                }
                KeyCode::Backspace => {
                    form.password.pop();
                }
                KeyCode::Enter => {
                    if let (Some(path), Some(_node)) = (
                        self.keys
                            .active
                            .and_then(|index| self.keys.entries.get(index)),
                        self.nodes
                            .active
                            .and_then(|index| self.nodes.entries.get(index)),
                    ) {
                        self.dashboard
                            .unlock_wallet(path.clone(), std::mem::take(&mut form.password));
                        self.dialog = None;
                    } else {
                        form.error = Some("Select a wallet and node first".into());
                    }
                }
                _ => {}
            },
            None => {}
        }
    }

    async fn finish_key(&mut self) -> bool {
        if !self
            .generating
            .as_ref()
            .is_some_and(JoinHandle::is_finished)
        {
            return false;
        }
        let job = self.generating.take().unwrap();
        let error = match job.await {
            Ok(Ok(path)) => {
                self.keys.highlight_or_add(path);
                self.keys.activate();
                self.dialog = None;
                self.notice = Some("Key file created and selected");
                return true;
            }
            Ok(Err(error)) => error.to_string(),
            Err(error) => error.to_string(),
        };
        if let Some(Dialog::NewKey(form)) = &mut self.dialog {
            form.error = Some(error);
            form.field = 0;
        }
        true
    }
}
