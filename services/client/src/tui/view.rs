use super::{App, Pane, motion::FrameEffects};
use crate::pmwallet_proto::TransactionStatus;
use ratatui::{
    Frame,
    layout::{Constraint, Layout, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span},
    widgets::{Block, BorderType, Borders, Paragraph, Wrap},
};

const BACKGROUND: Color = Color::Rgb(11, 15, 23);
const PANEL: Color = Color::Rgb(18, 24, 34);
const ACTIVE: Color = Color::Rgb(38, 48, 65);
const BORDER: Color = Color::Rgb(57, 71, 88);
const TEXT: Color = Color::Rgb(233, 239, 248);
const MUTED: Color = Color::Rgb(154, 171, 192);
const VIOLET: Color = Color::Rgb(189, 168, 255);
const TEAL: Color = Color::Rgb(110, 231, 183);
const AMBER: Color = Color::Rgb(255, 206, 126);
const RED: Color = Color::Rgb(255, 147, 168);
const BLUE: Color = Color::Rgb(126, 181, 255);

pub(super) fn render(frame: &mut Frame, app: &App, effects: FrameEffects) {
    let area = frame.area();
    frame.render_widget(Block::default().style(base(BACKGROUND)), area);
    if area.width < 48 || area.height < 19 {
        frame.render_widget(
            Paragraph::new("Resize to at least 48 × 19. F10 to quit.")
                .style(base(BACKGROUND))
                .wrap(Wrap { trim: true }),
            area,
        );
        return;
    }

    let value = match app.focus {
        Pane::Wallet => app.address.as_str(),
        Pane::Send => app
            .review
            .as_ref()
            .map_or_else(|| app.recipient.trim(), |(recipient, _)| recipient.as_str()),
        Pane::Activity => app.search.trim(),
        Pane::Nodes => {
            &app.nodes[if app.field == 0 {
                app.selected_node
            } else {
                app.active_node
            }]
        }
    };
    let value_rows = value
        .chars()
        .count()
        .div_ceil(usize::from(area.width - 2))
        .min(2) as u16;
    let [header, workspace, notice, selection, footer] = Layout::vertical([
        Constraint::Length(2),
        Constraint::Fill(1),
        Constraint::Length(2),
        Constraint::Length(value_rows),
        Constraint::Length(1),
    ])
    .areas(area);
    render_header(frame, header, app, effects);
    let workspace = workspace.inner(ratatui::layout::Margin::new(1, 0));
    let panels = if area.width < 76 && workspace.height >= 25 {
        let [wallet, nodes, send, activity] = Layout::vertical([
            Constraint::Length(6),
            Constraint::Fill(1),
            Constraint::Length(6),
            Constraint::Length(6),
        ])
        .spacing(1)
        .areas(workspace);
        [wallet, send, activity, nodes]
    } else {
        let [upper, lower] = Layout::vertical([Constraint::Fill(1); 2])
            .spacing(1)
            .areas(workspace);
        let [wallet, nodes] = Layout::horizontal([Constraint::Fill(1); 2])
            .spacing(1)
            .areas(upper);
        let [send, activity] = Layout::horizontal([Constraint::Fill(1); 2])
            .spacing(1)
            .areas(lower);
        [wallet, send, activity, nodes]
    };

    let cursor = effects
        .tick
        .is_none_or(|step| (step / 13).is_multiple_of(2));
    let targets = [
        (panels[0], Pane::Wallet),
        (panels[1], Pane::Send),
        (panels[2], Pane::Activity),
        (panels[3], Pane::Nodes),
    ];
    for (area, pane) in targets {
        let focused = pane == app.focus;
        let (title, color, change) = match pane {
            Pane::Wallet => ("F1 Wallet", TEAL, effects.balance.max(effects.height)),
            Pane::Send if app.review.is_some() => ("F2 Review transfer", AMBER, 0),
            Pane::Send => ("F2 Send", VIOLET, 0),
            Pane::Activity => ("F3 Activity", AMBER, effects.status),
            Pane::Nodes => ("F4 Nodes", BLUE, effects.node),
        };
        let strength = if focused {
            180_u8.saturating_add(effects.entrance / 3)
        } else {
            95
        };
        let border = blend(BORDER, color, strength.max(change));
        let inner = panel(frame, area, title, border, color, focused);
        match pane {
            Pane::Wallet => wallet(frame, inner, app, cursor),
            Pane::Send => send(frame, inner, app, cursor),
            Pane::Activity => activity(frame, inner, app, cursor),
            Pane::Nodes => nodes(frame, inner, app, cursor),
        }
    }

    render_feedback(
        frame,
        notice.inner(ratatui::layout::Margin::new(1, 0)),
        app,
        effects.tick,
    );
    if value_rows > 0 {
        frame.render_widget(
            Paragraph::new(value)
                .style(Style::new().fg(TEXT))
                .wrap(Wrap { trim: false }),
            selection.inner(ratatui::layout::Margin::new(1, 0)),
        );
    }
    render_footer(frame, footer, app);
}

fn render_header(frame: &mut Frame, area: Rect, app: &App, effects: FrameEffects) {
    frame.render_widget(Block::default().style(base(PANEL)), area);
    let [brand, connection] = Layout::vertical([Constraint::Length(1); 2])
        .areas(area.inner(ratatui::layout::Margin::new(1, 0)));
    let [name, wallet] =
        Layout::horizontal([Constraint::Fill(1), Constraint::Length(14)]).areas(brand);
    let glow = effects.tick.map_or(VIOLET, |step| {
        let wave = 40 - (step % 80).abs_diff(40);
        blend(VIOLET, TEXT, (wave * 4) as u8)
    });
    frame.render_widget(
        Line::from(vec![
            Span::styled("◈  ", accent(glow)),
            Span::styled("PM Wallet", accent(TEXT)),
        ]),
        name,
    );
    let (label, color) = if app.key.is_some() {
        ("● Unlocked", TEAL)
    } else {
        ("○ Locked", MUTED)
    };
    frame.render_widget(Line::styled(label, accent(color)).right_aligned(), wallet);
    let (state, color) = if app.balance_error.is_some() || app.status_error.is_some() {
        ("RPC error", RED)
    } else if app.balance.is_some() || app.status.is_some() {
        ("Live", TEAL)
    } else if app.key.is_some() || app.watched_tx.is_some() {
        ("Connecting", AMBER)
    } else {
        ("Selected", MUTED)
    };
    let icon = if state == "Connecting" {
        spinner(effects.tick)
    } else {
        "●"
    };
    frame.render_widget(
        Line::from(vec![
            Span::styled(format!("{icon} {state}  "), accent(color)),
            Span::styled(
                app.nodes[app.active_node].as_str(),
                Style::new().fg(blend(MUTED, VIOLET, effects.node)),
            ),
        ]),
        connection,
    );
}

fn render_feedback(frame: &mut Frame, area: Rect, app: &App, tick: Option<usize>) {
    let message = if let Some((label, _)) = &app.job {
        Some((format!("{}  {label}", spinner(tick)), AMBER))
    } else if let Some((message, error)) = &app.notice {
        Some((
            format!("{}  {message}", if *error { "!" } else { "✓" }),
            if *error { RED } else { TEAL },
        ))
    } else if app.focus == Pane::Nodes {
        app.balance_error
            .as_ref()
            .or(app.status_error.as_ref())
            .map(|error| (error.clone(), RED))
    } else {
        None
    };
    if let Some((message, color)) = message {
        frame.render_widget(
            Paragraph::new(message)
                .style(base(PANEL).fg(color))
                .wrap(Wrap { trim: true }),
            area,
        );
        if app.job.is_some()
            && let Some(step) = tick
        {
            let rail = Rect {
                y: area.y + 1,
                height: 1,
                ..area
            };
            let head = step % (usize::from(area.width) + 10);
            let trace = (0..usize::from(area.width))
                .map(|column| {
                    let glow = 200_u8.saturating_sub((head.abs_diff(column).min(10) * 25) as u8);
                    Span::styled("━", Style::new().fg(blend(PANEL, color, glow)))
                })
                .collect::<Vec<_>>();
            frame.render_widget(Line::from(trace), rail);
        }
    }
}

fn render_footer(frame: &mut Frame, area: Rect, app: &App) {
    let actions: &[(&str, &str)] = match app.focus {
        _ if app.review.is_some() => &[("Enter", "Confirm"), ("Esc", "Edit")],
        Pane::Wallet if app.key.is_some() => &[("F5", "Refresh")],
        Pane::Wallet if app.new_wallet => &[("Tab", "Field"), ("Enter", "Create")],
        Pane::Wallet => &[("Enter", "Unlock")],
        Pane::Send => &[("Tab", "Field"), ("Enter", "Review")],
        Pane::Activity => &[("Enter", "Watch")],
        Pane::Nodes => &[("↑↓", "Node"), ("Tab", "Field"), ("Enter", "Use")],
    };
    let motion = if app.motion { "FX:ON" } else { "FX:OFF" };
    let shortcuts: &[(&str, &str)] = if area.width >= 60 {
        &[("F9", motion), ("F10", "Quit")]
    } else {
        &[("F10", "Quit")]
    };
    let mut spans = Vec::new();
    for (key, label) in actions.iter().copied().chain(shortcuts.iter().copied()) {
        spans.push(Span::styled(
            format!(" {key} "),
            base(ACTIVE).fg(VIOLET).add_modifier(Modifier::BOLD),
        ));
        spans.push(Span::styled(format!("{label} "), Style::new().fg(MUTED)));
    }
    frame.render_widget(Line::from(spans).style(base(PANEL)), area);
}

fn spinner(tick: Option<usize>) -> &'static str {
    const FRAMES: [&str; 8] = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧"];
    tick.map_or("◌", |step| FRAMES[(step / 2) % FRAMES.len()])
}

fn wallet(frame: &mut Frame, area: Rect, app: &App, cursor: bool) {
    if app.key.is_none() {
        let [path, password, confirmation, action] = Layout::vertical([
            Constraint::Length(1),
            Constraint::Length(1),
            Constraint::Length(1),
            Constraint::Fill(1),
        ])
        .areas(area);
        let file = app.path.to_string_lossy();
        frame.render_widget(
            Line::styled(tail(&file, path.width as usize), Style::new().fg(MUTED)),
            path,
        );
        let locked = app.focus == Pane::Wallet;
        field(
            frame,
            password,
            "Password",
            &"•".repeat(app.password.chars().count()),
            "",
            locked && (!app.new_wallet || app.field == 0) && cursor,
        );
        if app.new_wallet {
            field(
                frame,
                confirmation,
                "Confirm",
                &"•".repeat(app.confirmation.chars().count()),
                "",
                locked && app.field == 1 && cursor,
            );
        }
        let label = if app.new_wallet {
            "Create a wallet"
        } else {
            "Unlock wallet"
        };
        frame.render_widget(Line::styled(label, accent(TEAL)), action);
        return;
    }
    let balance = app
        .balance
        .as_ref()
        .map_or_else(|| "—".into(), |value| value.balance.to_string());
    let height = app
        .balance
        .as_ref()
        .map_or_else(|| "—".into(), |value| value.block_height.to_string());
    let text = vec![
        metric("Balance", format!("{balance} coins"), TEAL),
        metric("Height", height, BLUE),
        Line::styled("Wallet address", Style::new().fg(MUTED)),
        Line::from(app.address.as_str()),
    ];
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: false }), area);
}

fn send(frame: &mut Frame, area: Rect, app: &App, cursor: bool) {
    if let Some((recipient, amount)) = &app.review {
        frame.render_widget(
            Paragraph::new(vec![
                metric("Amount", format!("{amount} coins"), AMBER),
                Line::styled("Recipient", Style::new().fg(MUTED)),
                Line::from(recipient.as_str()),
            ])
            .wrap(Wrap { trim: false }),
            area,
        );
        return;
    }
    let [recipient, amount, hint] = Layout::vertical([
        Constraint::Length(1),
        Constraint::Length(1),
        Constraint::Fill(1),
    ])
    .areas(area);
    let editing = app.focus == Pane::Send && app.key.is_some();
    field(
        frame,
        recipient,
        "Recipient",
        &app.recipient,
        "Wallet address",
        editing && app.field == 0 && cursor,
    );
    field(
        frame,
        amount,
        "Amount",
        &app.amount,
        "Coins",
        editing && app.field == 1 && cursor,
    );
    if app.key.is_none() {
        frame.render_widget(
            Paragraph::new("Unlock to send").style(Style::new().fg(MUTED)),
            hint,
        );
    }
}

fn activity(frame: &mut Frame, area: Rect, app: &App, cursor: bool) {
    let [search, result] = Layout::vertical([Constraint::Length(1), Constraint::Fill(1)])
        .spacing(u16::from(area.height >= 4))
        .areas(area);
    field(
        frame,
        search,
        "txId",
        &app.search,
        "Transaction ID",
        app.focus == Pane::Activity && cursor,
    );
    let lines = if let Some(response) = &app.status {
        let (label, color) = match TransactionStatus::try_from(response.status) {
            Ok(TransactionStatus::Pending) => ("Pending", AMBER),
            Ok(TransactionStatus::Confirmed) => ("Confirmed", TEAL),
            Ok(TransactionStatus::Finalized) => ("Finalized", TEAL),
            Ok(TransactionStatus::Rejected) => ("Rejected", RED),
            Ok(TransactionStatus::NotFound) => ("Not found", MUTED),
            _ => ("Unknown status", MUTED),
        };
        vec![
            Line::styled(label, accent(color)),
            metric("Confirmations", response.confirmations.to_string(), color),
        ]
    } else if let Some(error) = &app.status_error {
        vec![Line::styled(error.as_str(), Style::new().fg(RED))]
    } else if app.watched_tx.is_some() {
        vec![Line::styled("Waiting for status…", Style::new().fg(MUTED))]
    } else {
        vec![Line::styled(
            "Enter to watch a transaction",
            Style::new().fg(MUTED),
        )]
    };
    frame.render_widget(Paragraph::new(lines).wrap(Wrap { trim: false }), result);
}

fn nodes(frame: &mut Frame, area: Rect, app: &App, cursor: bool) {
    let count = area
        .height
        .saturating_sub(1)
        .min(app.nodes.len().min(u16::MAX as usize) as u16);
    let [list, address] =
        Layout::vertical([Constraint::Length(count), Constraint::Length(1)]).areas(area);
    let start = (app.selected_node + 1).saturating_sub(usize::from(list.height));
    let lines = app
        .nodes
        .iter()
        .enumerate()
        .skip(start)
        .take(usize::from(list.height))
        .map(|(index, endpoint)| {
            let active = index == app.active_node;
            let focus = index == app.selected_node && app.focus == Pane::Nodes && app.field == 0;
            let label = if list.width < 35 {
                endpoint.strip_prefix("http://").unwrap_or(endpoint)
            } else {
                endpoint
            };
            Line::from(vec![
                Span::styled(
                    if active { "● " } else { "○ " },
                    accent(if active { TEAL } else { MUTED }),
                ),
                Span::raw(label),
            ])
            .style(base(if focus { ACTIVE } else { PANEL }))
        })
        .collect::<Vec<_>>();
    frame.render_widget(Paragraph::new(lines), list);
    field(
        frame,
        address,
        "Add node",
        &app.node_input,
        "host:port",
        app.focus == Pane::Nodes && app.field == 1 && cursor,
    );
}

fn field(
    frame: &mut Frame,
    area: Rect,
    label: &'static str,
    value: &str,
    placeholder: &str,
    cursor: bool,
) {
    let label_width = area.width.min(11).min(area.width / 2);
    let [key, input] =
        Layout::horizontal([Constraint::Length(label_width), Constraint::Fill(1)]).areas(area);
    frame.render_widget(Line::styled(label, Style::new().fg(MUTED)), key);
    let width = input.width.saturating_sub(1 + u16::from(cursor)) as usize;
    let shown = if value.is_empty() {
        placeholder
    } else {
        tail(value, width)
    };
    let style = Style::new().fg(if value.is_empty() { MUTED } else { TEXT });
    frame.render_widget(
        Line::from(vec![
            Span::raw(" "),
            Span::styled(shown, style),
            Span::styled(if cursor { "▏" } else { "" }, accent(VIOLET)),
        ])
        .style(base(ACTIVE)),
        input,
    );
}

fn metric(label: &'static str, value: String, color: Color) -> Line<'static> {
    Line::from(vec![
        Span::styled(format!("{label}  "), Style::new().fg(MUTED)),
        Span::styled(value, accent(color)),
    ])
}

fn panel(
    frame: &mut Frame,
    area: Rect,
    title: &'static str,
    border: Color,
    color: Color,
    focused: bool,
) -> Rect {
    let block = Block::default()
        .title(Line::styled(
            format!(" {title} "),
            accent(if focused { color } else { MUTED }),
        ))
        .borders(Borders::ALL)
        .border_type(BorderType::Rounded)
        .border_style(Style::new().fg(border))
        .style(base(PANEL));
    let inner = block.inner(area).inner(ratatui::layout::Margin::new(1, 0));
    frame.render_widget(block, area);
    inner
}

fn blend(from: Color, to: Color, strength: u8) -> Color {
    if strength == 0 {
        return from;
    }
    let (Color::Rgb(r1, g1, b1), Color::Rgb(r2, g2, b2)) = (from, to) else {
        return to;
    };
    let weight = u16::from(strength);
    let channel = |a, b| ((u16::from(a) * (255 - weight) + u16::from(b) * weight) / 255) as u8;
    Color::Rgb(channel(r1, r2), channel(g1, g2), channel(b1, b2))
}

fn tail(value: &str, width: usize) -> &str {
    let start = value
        .char_indices()
        .rev()
        .nth(width)
        .map_or(0, |(index, ch)| index + ch.len_utf8());
    &value[start..]
}

fn base(background: Color) -> Style {
    Style::new().bg(background).fg(TEXT)
}

fn accent(color: Color) -> Style {
    Style::new().fg(color).add_modifier(Modifier::BOLD)
}
