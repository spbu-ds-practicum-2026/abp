use super::dashboard::TransferForm;
use crate::pmwallet_proto::TransactionStatus;
use ratatui::{
    Frame,
    layout::{Constraint, Layout, Margin, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span},
    widgets::{Block, Borders, Clear, Paragraph, Wrap},
};

use super::{
    App, Category, Choices, Dialog, NodeForm, Screen, browser::Browser, new_key::NewKey, ping,
};

const GREEN: Color = Color::Rgb(106, 255, 104);
const MAGENTA: Color = Color::Rgb(237, 86, 239);
const TEXT: Color = Color::Rgb(234, 237, 235);
const MUTED: Color = Color::Rgb(153, 165, 157);
const RED: Color = Color::Rgb(255, 107, 107);
const SELECTED: Color = Color::Rgb(29, 49, 32);

pub(super) fn render(frame: &mut Frame, app: &App) {
    let area = frame.area();
    frame.render_widget(
        Block::default().style(Style::new().fg(TEXT).bg(Color::Black)),
        area,
    );
    if area.width < 42 || area.height < 13 {
        frame.render_widget("Resize to at least 42 × 13 · F10 quit", area);
        return;
    }
    let [header, body, notice, footer] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Fill(1),
        Constraint::Length(1),
        Constraint::Length(1),
    ])
    .areas(area);
    frame.render_widget(
        Line::from(vec![
            Span::styled(" PM Wallet ", accent(GREEN)),
            Span::styled("─ ", Style::new().fg(MUTED)),
            Span::styled(
                match app.screen {
                    Screen::Main => "Dashboard",
                    Screen::Help => "Help",
                    Screen::Setup => "Setup",
                },
                accent(TEXT),
            ),
        ]),
        header,
    );

    match app.screen {
        Screen::Main => dashboard(frame, body, app),
        Screen::Help => help(frame, body),
        Screen::Setup => setup(frame, body, app),
    }
    if let Some(message) = app.notice {
        frame.render_widget(Line::styled(message, Style::new().fg(GREEN)), notice);
    } else if app.screen == Screen::Main {
        if app.dashboard.is_sending() {
            frame.render_widget(
                Line::styled("Submitting transaction…", accent(GREEN)),
                notice,
            );
        } else if let Some(result) = &app.dashboard.submitted {
            match result {
                Ok(txid) => frame.render_widget(
                    Line::styled(format!("Submitted {txid}"), accent(GREEN)),
                    notice,
                ),
                Err(error) => {
                    frame.render_widget(Line::styled(error.as_str(), accent(RED)), notice)
                }
            }
        }
    }
    match &app.dialog {
        Some(Dialog::Node(form)) => node_dialog(frame, body, form),
        Some(Dialog::File(browser)) => file_dialog(frame, body, browser),
        Some(Dialog::NewKey(form)) => new_key_dialog(frame, body, form, app.generating.is_some()),
        Some(Dialog::Transfer(form)) => transfer_dialog(frame, body, form),
        Some(Dialog::Wallet(form)) => wallet_dialog(frame, body, form),
        None => {}
    }
    let keys = match (&app.dialog, app.screen, app.category_focus) {
        (Some(Dialog::Node(_)), _, _) => "[Enter] next / add  [↑↓] fields  [Esc] cancel",
        (Some(Dialog::File(_)), _, _) => "[hjkl] move  [Enter] open  [n]ew key  [Esc]",
        (Some(Dialog::NewKey(_)), _, _) => "[Enter] next / create  [↑↓] fields  [Esc] back",
        (Some(Dialog::Transfer(_)), _, _) => "[Enter] next / send  [↑↓] fields  [Esc] cancel",
        (Some(Dialog::Wallet(_)), _, _) => "[Enter] unlock wallet  [Esc] cancel",
        (None, Screen::Main, _) if app.dashboard.blockchain => {
            "[F1] Help [F2] Setup [PgUp/PgDn] blocks [t]ransactions [m]ining [b] close"
        }
        (None, Screen::Main, _) if app.dashboard.transactions => {
            "[F1] Help [F2] Setup [n]ew [hl] page [m]ining [b]lockchain [t] close"
        }
        (None, Screen::Main, _) => {
            "[F1] Help [F2] Setup [u]nlock [t]ransaction [m]ining [b]lockchain [q]uit"
        }
        (None, Screen::Help, _) => "[Esc] dashboard  [F2] Setup  [q]uit",
        (None, Screen::Setup, _) if app.category == Category::Nodes => {
            if app.category_focus {
                "[Esc] dashboard  [jk] category  [l] list  [a]uto"
            } else {
                "[Esc] back [h/jk] [Enter] manual [a]uto [d]elete [n]ew"
            }
        }
        (None, Screen::Setup, true) => "[Esc] dashboard  [jk] category  [l] list",
        (None, Screen::Setup, false) => "[Esc] back [h/jk] [Enter] [d]elete [n]ew",
    };
    frame.render_widget(
        Line::styled(
            keys,
            accent(if app.dialog.is_some() { MAGENTA } else { GREEN }),
        ),
        footer,
    );
}

fn help(frame: &mut Frame, area: Rect) {
    let inner = panel(frame, area, "Help", GREEN);
    let lines = [
        "[Esc] Dashboard   [F2] Setup   [q] Quit",
        "Dashboard: t transactions · m mining progress · b blockchain · n new transfer",
        "",
        "In Setup",
        "  ↑ / k and ↓ / j    Move through entries",
        "  h / l or ← / →    Move between panes",
        "  Enter            Pin a node or select a key file",
        "  a                Automatically select the lowest-latency node",
        "  n                Add a node or browse for a key file",
        "  d                Remove the highlighted entry",
        "",
        "In the file browser",
        "  Enter            Open a directory or add a file",
        "  n                Create a new key in this directory",
        "  l / →             Open the highlighted directory",
        "  h / ← / Backspace Go to the parent directory",
        "  Esc              Close the dialog",
    ];
    frame.render_widget(
        Paragraph::new(lines.join("\n")).wrap(Wrap { trim: false }),
        inner,
    );
}

fn setup(frame: &mut Frame, area: Rect, app: &App) {
    let [menu, details] = Layout::horizontal([Constraint::Length(13), Constraint::Fill(1)])
        .spacing(1)
        .areas(area);
    let inner = panel(
        frame,
        menu,
        "Setup",
        if app.category_focus { GREEN } else { MUTED },
    );
    frame.render_widget(
        Paragraph::new(vec![
            menu_row("Nodes", app.category == Category::Nodes, app.category_focus),
            menu_row("Keys", app.category == Category::Keys, app.category_focus),
        ]),
        inner,
    );

    let border = if app.category_focus { MUTED } else { GREEN };
    match app.category {
        Category::Nodes => {
            let title = if app.auto_node {
                "Nodes (auto)"
            } else {
                "Nodes (manual)"
            };
            let inner = panel(frame, details, title, border);
            let [addresses, status] =
                Layout::horizontal([Constraint::Fill(1), Constraint::Length(9)]).areas(inner);
            choices(frame, addresses, &app.nodes, !app.category_focus, |value| {
                value.clone()
            });
            let count = usize::from(status.height);
            let start = (app.nodes.cursor + 1).saturating_sub(count);
            let lines = app
                .nodes
                .entries
                .iter()
                .enumerate()
                .skip(start)
                .take(count)
                .map(|(index, endpoint)| {
                    let (label, color) = match app.ping.status(endpoint) {
                        ping::Status::Checking => ("checking".into(), MUTED),
                        ping::Status::Online(latency) => {
                            (format!("{} ms", latency.as_millis()), GREEN)
                        }
                        ping::Status::Offline => ("offline".into(), RED),
                    };
                    Line::styled(
                        label,
                        row_style(!app.category_focus && index == app.nodes.cursor).fg(color),
                    )
                    .right_aligned()
                })
                .collect::<Vec<_>>();
            frame.render_widget(Paragraph::new(lines), status);
        }
        Category::Keys => {
            let inner = panel(frame, details, "Key files", border);
            choices(frame, inner, &app.keys, !app.category_focus, |value| {
                let name = value
                    .file_name()
                    .unwrap_or(value.as_os_str())
                    .to_string_lossy();
                match value.parent() {
                    Some(parent) if !parent.as_os_str().is_empty() => {
                        format!("{name}  {}", parent.display())
                    }
                    _ => name.into_owned(),
                }
            });
        }
    }
}

fn menu_row(label: &'static str, selected: bool, focused: bool) -> Line<'static> {
    Line::styled(
        format!("{} {label}", if selected { "›" } else { " " }),
        if selected && focused {
            accent(GREEN).bg(SELECTED)
        } else if selected {
            accent(TEXT)
        } else {
            Style::new().fg(MUTED)
        },
    )
}

fn choices<T>(
    frame: &mut Frame,
    area: Rect,
    choices: &Choices<T>,
    focused: bool,
    label: impl Fn(&T) -> String,
) {
    if choices.entries.is_empty() {
        frame.render_widget(
            Line::styled("No entries · [n]ew", Style::new().fg(MUTED)),
            area,
        );
        return;
    }
    let visible = usize::from(area.height);
    let start = (choices.cursor + 1).saturating_sub(visible);
    let lines = choices
        .entries
        .iter()
        .enumerate()
        .skip(start)
        .take(visible)
        .map(|(index, item)| {
            let active = Some(index) == choices.active;
            let current = focused && index == choices.cursor;
            Line::from(vec![
                Span::styled(if current { "› " } else { "  " }, accent(GREEN)),
                Span::styled(
                    if active { "● " } else { "○ " },
                    Style::new().fg(if active { GREEN } else { MUTED }),
                ),
                Span::raw(label(item)),
            ])
            .style(row_style(current))
        })
        .collect::<Vec<_>>();
    frame.render_widget(Paragraph::new(lines), area);
}

fn node_dialog(frame: &mut Frame, area: Rect, form: &NodeForm) {
    let inner = dialog(frame, area, "New node", 62, 7);
    let [host, port, error] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Fill(1),
    ])
    .areas(inner);
    input(
        frame,
        host,
        "Address",
        &form.host,
        "hostname or IP",
        !form.edit_port,
    );
    input(
        frame,
        port,
        "Port",
        &form.port,
        "5051 (default)",
        form.edit_port,
    );
    if let Some(message) = form.error {
        frame.render_widget(
            Paragraph::new(message)
                .style(Style::new().fg(RED))
                .wrap(Wrap { trim: true }),
            error,
        );
    }
}

fn new_key_dialog(frame: &mut Frame, area: Rect, form: &NewKey, generating: bool) {
    let inner = dialog(frame, area, "Create key file", 66, 8);
    let [directory, name, password, confirmation, feedback] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Fill(1),
    ])
    .areas(inner);
    frame.render_widget(
        Line::styled(
            form.browser.directory.to_string_lossy(),
            Style::new().fg(GREEN),
        ),
        directory,
    );
    input(
        frame,
        name,
        "File name",
        &form.name,
        "wallet.key",
        form.field == 0,
    );
    input(
        frame,
        password,
        "Password",
        &"•".repeat(form.password.chars().count()),
        "",
        form.field == 1,
    );
    input(
        frame,
        confirmation,
        "Confirm",
        &"•".repeat(form.confirmation.chars().count()),
        "",
        form.field == 2,
    );
    if generating {
        frame.render_widget(
            Line::styled("Creating encrypted key…", Style::new().fg(GREEN)),
            feedback,
        );
    } else if let Some(error) = &form.error {
        frame.render_widget(
            Paragraph::new(error.as_str())
                .style(Style::new().fg(RED))
                .wrap(Wrap { trim: true }),
            feedback,
        );
    }
}

fn file_dialog(frame: &mut Frame, area: Rect, browser: &Browser) {
    let inner = dialog(
        frame,
        area,
        "Choose key file",
        82,
        area.height.saturating_sub(2),
    );
    let [directory, files, error] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Fill(1),
        Constraint::Length(u16::from(browser.error.is_some())),
    ])
    .areas(inner);
    frame.render_widget(
        Line::styled(browser.directory.to_string_lossy(), Style::new().fg(GREEN)),
        directory,
    );
    let visible = usize::from(files.height);
    let start = (browser.cursor + 1).saturating_sub(visible);
    let lines = browser
        .entries
        .iter()
        .enumerate()
        .skip(start)
        .take(visible)
        .map(|(index, entry)| {
            let parent = browser.directory.parent() == Some(entry.path.as_path());
            let name = if parent {
                "..".into()
            } else {
                entry
                    .path
                    .file_name()
                    .unwrap_or(entry.path.as_os_str())
                    .to_string_lossy()
            };
            let prefix = if entry.directory { "/ " } else { "  " };
            let mark = if index == browser.cursor {
                "› "
            } else {
                "  "
            };
            Line::from(vec![
                Span::styled(mark, accent(GREEN)),
                Span::styled(prefix, accent(MAGENTA)),
                Span::raw(name),
            ])
            .style(row_style(index == browser.cursor))
        })
        .collect::<Vec<_>>();
    frame.render_widget(Paragraph::new(lines), files);
    if let Some(message) = &browser.error {
        frame.render_widget(Line::styled(message.as_str(), Style::new().fg(RED)), error);
    }
}

fn input(
    frame: &mut Frame,
    area: Rect,
    label: &'static str,
    value: &str,
    placeholder: &'static str,
    focused: bool,
) {
    let value_width = usize::from(area.width.saturating_sub(12));
    let start = value
        .char_indices()
        .rev()
        .nth(value_width)
        .map_or(0, |(index, ch)| index + ch.len_utf8());
    frame.render_widget(
        Line::from(vec![
            Span::styled(format!("{label:<10}"), Style::new().fg(MUTED)),
            if value.is_empty() {
                Span::styled(placeholder, Style::new().fg(MUTED))
            } else {
                Span::raw(&value[start..])
            },
            Span::styled(if focused { "▏" } else { "" }, accent(GREEN)),
        ])
        .style(row_style(focused)),
        area,
    );
}

fn dialog(frame: &mut Frame, area: Rect, title: &'static str, width: u16, height: u16) -> Rect {
    let width = width.min(area.width.saturating_sub(2));
    let height = height.min(area.height);
    let bounds = Rect::new(
        area.x + (area.width - width) / 2,
        area.y + (area.height - height) / 2,
        width,
        height,
    );
    frame.render_widget(Clear, bounds);
    panel(frame, bounds, title, MAGENTA)
}

fn panel(frame: &mut Frame, area: Rect, title: &str, border: Color) -> Rect {
    let block = Block::default()
        .title(Line::styled(format!(" {title} "), accent(TEXT)))
        .borders(Borders::ALL)
        .border_style(Style::new().fg(border))
        .style(Style::new().bg(Color::Black));
    let inner = block.inner(area).inner(Margin::new(1, 0));
    frame.render_widget(block, area);
    inner
}

fn accent(color: Color) -> Style {
    Style::new().fg(color).add_modifier(Modifier::BOLD)
}

fn row_style(selected: bool) -> Style {
    if selected {
        Style::new().fg(TEXT).bg(SELECTED)
    } else {
        Style::new().fg(TEXT)
    }
}

fn dashboard(frame: &mut Frame, area: Rect, app: &App) {
    let [node, history] = Layout::vertical([Constraint::Length(7), Constraint::Fill(1)])
        .spacing(1)
        .areas(area);
    let [node, wallet] = Layout::horizontal([Constraint::Fill(1), Constraint::Fill(1)])
        .spacing(1)
        .areas(node);
    let title = if app.auto_node {
        "Node (auto)"
    } else {
        "Node (manual)"
    };
    let inner = panel(frame, node, title, GREEN);
    let mut lines = Vec::new();
    if let Some(endpoint) = app
        .nodes
        .active
        .and_then(|index| app.nodes.entries.get(index))
    {
        let link = match app.ping.status(endpoint) {
            ping::Status::Online(latency) => format!("{} ms", latency.as_millis()),
            ping::Status::Offline => "Offline".into(),
            ping::Status::Checking => "Checking…".into(),
        };
        lines.push(Line::from(vec![
            Span::styled(link, accent(GREEN)),
            Span::raw(format!("  {endpoint}")),
        ]));
        match &app.dashboard.stats {
            Some(Ok(stats)) => {
                let cpu = stats
                    .cpu_percent
                    .map_or("—".into(), |value| format!("{value:.1}%"));
                let rate = stats
                    .blocks_per_minute
                    .map_or("—".into(), |value| format!("{value:.2} blocks/min"));
                lines.push(Line::from(format!("CPU process  {cpu}")));
                lines.push(Line::from(format!("Mining rate  {rate}")));
                lines.push(Line::from(format!("Chain height {}", stats.block_height)));
                let levels = ['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█'];
                let graph: String = app
                    .dashboard
                    .cpu_samples
                    .iter()
                    .map(|value| {
                        let index = ((value.clamp(0.0, 100.0) / 100.0) * 7.0).round() as usize;
                        levels[index]
                    })
                    .collect();
                lines.push(Line::from(vec![
                    Span::styled("CPU history   ", Style::new().fg(MUTED)),
                    Span::styled(graph, accent(GREEN)),
                ]));
            }
            Some(Err(error)) => lines.push(Line::styled(
                format!("Metrics unavailable: {error}"),
                Style::new().fg(RED),
            )),
            None => lines.push(Line::styled(
                "Reading node metrics…",
                Style::new().fg(MUTED),
            )),
        }
    } else {
        lines.push(Line::styled(
            "Choose a node in Setup",
            Style::new().fg(MUTED),
        ));
    }
    frame.render_widget(Paragraph::new(lines).wrap(Wrap { trim: true }), inner);
    let wallet_title = app
        .keys
        .active
        .and_then(|index| app.keys.entries.get(index))
        .and_then(|path| path.file_name())
        .map_or_else(
            || "Selected wallet".to_owned(),
            |name| name.to_string_lossy().into_owned(),
        );
    let address = app.dashboard.wallet_address();
    let title = if address.is_some() {
        format!("Wallet address · {wallet_title}")
    } else {
        "Selected wallet".to_owned()
    };
    let inner = panel(frame, wallet, &title, MAGENTA);
    let mut wallet_lines = Vec::new();
    if let Some(bytes) = address {
        wallet_lines.push(Line::styled(
            crate::transaction::hex(bytes),
            accent(MAGENTA),
        ));
    }
    wallet_lines.extend(match &app.dashboard.wallet_balance {
        Some(Ok(balance)) => vec![
            Line::from(format!("Balance  {} coins", balance.balance)),
            Line::from(format!("At block {}", balance.block_height)),
        ],
        Some(Err(error)) => vec![Line::styled(error.as_str(), Style::new().fg(RED))],
        None if app.dashboard.wallet_unlocking() => vec![Line::styled(
            "Decrypting wallet key…",
            Style::new().fg(MAGENTA),
        )],
        None if address.is_some() => {
            vec![Line::styled("Reading balance…", Style::new().fg(MUTED))]
        }
        None if wallet_title != "Selected wallet" => vec![
            Line::styled(wallet_title.as_str(), Style::new().fg(MUTED)),
            Line::styled("Unlock for address and balance", Style::new().fg(MUTED)),
            Line::from("Press [u] and enter password"),
        ],
        None => vec![Line::styled(
            "Choose a key in Setup",
            Style::new().fg(MUTED),
        )],
    });
    frame.render_widget(
        Paragraph::new(wallet_lines).wrap(Wrap { trim: true }),
        inner,
    );
    if app.dashboard.blockchain {
        let [blocks_area, mining_area] = Layout::horizontal([
            Constraint::Percentage(if app.dashboard.mining { 68 } else { 100 }),
            Constraint::Percentage(if app.dashboard.mining { 32 } else { 0 }),
        ])
        .areas(history);
        let inner = panel(frame, blocks_area, "Blockchain · PgUp/PgDn pages", GREEN);
        let phase = (app.animation_epoch.elapsed().as_millis() / 120) as usize;
        let lines =
            match &app.dashboard.blocks {
                Some(Ok(page)) => {
                    let mut lines = Vec::new();
                    for (index, block) in page.blocks.iter().enumerate() {
                        lines.push(Line::from(vec![
                            Span::styled(format!(" #{:<7} ", block.height), accent(GREEN)),
                            Span::raw(format!(
                                "{}  nonce {}  tx {}",
                                block.hash, block.nonce, block.transactions
                            )),
                        ]));
                        if index + 1 < page.blocks.len() {
                            let arrow = if (phase + index) % 4 < 2 {
                                "  │
  ▼"
                            } else {
                                "  ┃
  ▼"
                            };
                            lines.extend(arrow.lines().map(|line| {
                                Line::styled(line.to_owned(), Style::new().fg(MAGENTA))
                            }));
                        } else {
                            lines.push(Line::styled(
                                format!("  ↳ previous {}", block.previous_hash),
                                Style::new().fg(MUTED),
                            ));
                        }
                    }
                    if lines.is_empty() {
                        lines.push(Line::styled(
                            "No blocks on this page",
                            Style::new().fg(MUTED),
                        ));
                    }
                    lines
                }
                Some(Err(error)) => vec![Line::styled(error.as_str(), Style::new().fg(RED))],
                None => vec![Line::styled(
                    format!(
                        "{} Loading blocks from shards…",
                        ["◐", "◓", "◑", "◒"][phase % 4]
                    ),
                    Style::new().fg(MUTED),
                )],
            };
        frame.render_widget(Paragraph::new(lines), inner);
        if app.dashboard.mining {
            mining_panel(frame, mining_area, app);
        }
    } else if app.dashboard.mining && !app.dashboard.transactions {
        mining_panel(frame, history, app);
    } else if app.dashboard.transactions {
        let [transaction_area, mining_area] = Layout::horizontal([
            Constraint::Percentage(if app.dashboard.mining { 68 } else { 100 }),
            Constraint::Percentage(if app.dashboard.mining { 32 } else { 0 }),
        ])
        .areas(history);
        let inner = panel(frame, transaction_area, "Transactions", MAGENTA);
        transactions(frame, inner, app);
        if app.dashboard.mining {
            mining_panel(frame, mining_area, app);
        }
    }
}

fn mining_panel(frame: &mut Frame, mining_area: Rect, app: &App) {
    let inner = panel(frame, mining_area, "Mining status", GREEN);
    let phase = (app.animation_epoch.elapsed().as_millis() / 120) as usize;
    render_progress(frame, inner, app.dashboard.progress.as_ref(), phase);
}

fn render_progress(
    frame: &mut Frame,
    inner: Rect,
    progress: Option<&Result<crate::pmwallet_proto::GetMiningProgressResponse, String>>,
    phase: usize,
) {
    let lines = match progress {
        Some(Ok(progress)) if !progress.miners.is_empty() => progress
            .miners
            .iter()
            .flat_map(|miner| {
                let trail = (0..20)
                    .map(|position| if position == phase % 20 { '◆' } else { '─' })
                    .collect::<String>();
                vec![
                    Line::styled(
                        format!(
                            "{} Block #{}",
                            ["◐", "◓", "◑", "◒"][phase % 4],
                            miner.height
                        ),
                        accent(GREEN),
                    ),
                    Line::styled("Miner address", Style::new().fg(MUTED)),
                    Line::styled(miner.miner_address.as_str(), accent(GREEN)),
                    Line::styled(trail, Style::new().fg(MAGENTA)),
                    Line::from(format!("Attempts  {}", miner.attempts)),
                    Line::from(format!("Nonce     {}", miner.nonce)),
                    Line::from(format!("Hash      {}", miner.hash)),
                    Line::from(""),
                ]
            })
            .collect(),
        Some(Ok(_)) => vec![Line::styled("No active miner", Style::new().fg(MUTED))],
        Some(Err(error)) => vec![Line::styled(error.as_str(), Style::new().fg(RED))],
        None => vec![Line::styled(
            format!(
                "{} Waiting for miner progress…",
                ["◐", "◓", "◑", "◒"][phase % 4]
            ),
            Style::new().fg(MUTED),
        )],
    };
    frame.render_widget(Paragraph::new(lines).wrap(Wrap { trim: true }), inner);
}

fn transactions(frame: &mut Frame, inner: Rect, app: &App) {
    let lines = match &app.dashboard.history {
        Some(Ok(page)) if !page.transactions.is_empty() => {
            let visible = usize::from(inner.height.saturating_sub(2));
            let start = (app.dashboard.cursor + 1).saturating_sub(visible);
            let mut rows = vec![
                Line::styled(
                    format!(
                        "Page {}   ↑↓/jk move   PgUp/PgDn page",
                        app.dashboard.offset / 50 + 1
                    ),
                    Style::new().fg(MUTED),
                ),
                Line::styled(
                    "  Status    Block  From            To              TxID",
                    Style::new().fg(GREEN).bold(),
                ),
            ];
            rows.extend(
                page.transactions
                    .iter()
                    .enumerate()
                    .skip(start)
                    .take(visible)
                    .map(|(index, tx)| {
                        let selected = app.dashboard.cursor == index;
                        let (status, color) = match TransactionStatus::try_from(tx.status) {
                            Ok(TransactionStatus::Pending) => ("Pending", MAGENTA),
                            Ok(TransactionStatus::Confirmed) => ("Confirmed", GREEN),
                            Ok(TransactionStatus::Finalized) => ("Finalized", GREEN),
                            Ok(TransactionStatus::Rejected) => ("Rejected", RED),
                            _ => ("Unknown", MUTED),
                        };
                        let height = tx
                            .block_height
                            .map_or_else(|| "—".to_owned(), |height| height.to_string());
                        let sender = short_address(tx.sender.as_str());
                        let recipient = tx
                            .recipients
                            .first()
                            .map_or_else(|| "—".to_owned(), |address| short_address(address));
                        Line::from(vec![
                            Span::styled(
                                format!(
                                    "{} {:<9} {:<6} {:<15} {:<15} ",
                                    if selected { "›" } else { " " },
                                    status,
                                    height,
                                    sender,
                                    recipient,
                                ),
                                accent(color),
                            ),
                            Span::raw(tx.tx_id.as_str()),
                        ])
                        .style(row_style(selected))
                    }),
            );
            rows
        }
        Some(Ok(_)) => vec![Line::styled("No transactions", Style::new().fg(MUTED))],
        Some(Err(error)) => vec![Line::styled(error.as_str(), Style::new().fg(RED))],
        None => vec![Line::styled(
            if app.nodes.active.is_some() {
                "Reading transactions…"
            } else {
                "Choose a node in Setup"
            },
            Style::new().fg(MUTED),
        )],
    };
    frame.render_widget(Paragraph::new(lines), inner);
}

fn transfer_dialog(frame: &mut Frame, area: Rect, form: &TransferForm) {
    let inner = dialog(frame, area, "New transaction", 82, 8);
    let [recipient, amount, password, error] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Fill(1),
    ])
    .areas(inner);
    input(
        frame,
        recipient,
        "Recipient",
        &form.recipient,
        "Wallet address",
        form.field == 0,
    );
    input(
        frame,
        amount,
        "Amount",
        &form.amount,
        "Coins",
        form.field == 1,
    );
    input(
        frame,
        password,
        "Password",
        &"•".repeat(form.password.chars().count()),
        "",
        form.field == 2,
    );
    if let Some(message) = form.error {
        frame.render_widget(
            Paragraph::new(message)
                .style(Style::new().fg(RED))
                .wrap(Wrap { trim: true }),
            error,
        );
    }
}

fn wallet_dialog(frame: &mut Frame, area: Rect, form: &super::WalletForm) {
    let inner = dialog(frame, area, "Unlock wallet", 62, 6);
    let [password, error] =
        Layout::vertical([Constraint::Length(1), Constraint::Fill(1)]).areas(inner);
    input(
        frame,
        password,
        "Password",
        &"•".repeat(form.password.chars().count()),
        "",
        true,
    );
    if let Some(message) = &form.error {
        frame.render_widget(
            Paragraph::new(message.as_str()).style(Style::new().fg(RED)),
            error,
        );
    }
}

fn short_address(address: &str) -> String {
    if address.is_empty() {
        return "—".to_owned();
    }
    format!("{}…{}", &address[..8], &address[address.len() - 6..])
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pmwallet_proto::{GetMiningProgressResponse, MiningProgress};
    use ratatui::{Terminal, backend::TestBackend};

    #[test]
    fn narrow_mining_panel_shows_full_reward_address() {
        let address = "0123456789abcdef".repeat(4);
        let progress = Ok(GetMiningProgressResponse {
            miners: vec![MiningProgress {
                miner_address: address.clone(),
                ..Default::default()
            }],
        });
        let mut terminal = Terminal::new(TestBackend::new(21, 11)).unwrap();
        terminal
            .draw(|frame| {
                render_progress(frame, frame.area(), Some(&progress), 0);
            })
            .unwrap();
        let text: String = terminal
            .backend()
            .buffer()
            .content()
            .iter()
            .map(|cell| cell.symbol().trim())
            .collect();
        assert!(text.contains(&format!("Mineraddress{address}")));
    }
}
