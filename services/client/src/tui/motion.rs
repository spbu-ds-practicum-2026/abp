use super::{App, Pane};
use std::time::{Duration, Instant};

struct Scene {
    focus: Pane,
    unlocked: bool,
    review: bool,
    node: usize,
    balance: Option<u64>,
    height: Option<u64>,
    status: Option<(i32, u64)>,
}

pub(super) struct Motion {
    scene: Option<Scene>,
    opened: Option<Instant>,
    balance: Option<Instant>,
    height: Option<Instant>,
    status: Option<Instant>,
    node: Option<Instant>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) struct FrameEffects {
    pub tick: Option<usize>,
    pub entrance: u8,
    pub balance: u8,
    pub height: u8,
    pub status: u8,
    pub node: u8,
}

impl Motion {
    pub fn new() -> Self {
        Self {
            scene: None,
            opened: None,
            balance: None,
            height: None,
            status: None,
            node: None,
        }
    }

    pub fn sample(&mut self, app: &App, now: Instant, started: Instant) -> FrameEffects {
        let scene = Scene {
            focus: app.focus,
            unlocked: app.key.is_some(),
            review: app.review.is_some(),
            node: app.active_node,
            balance: app.balance.as_ref().map(|value| value.balance),
            height: app.balance.as_ref().map(|value| value.block_height),
            status: app
                .status
                .as_ref()
                .map(|value| (value.status, value.confirmations)),
        };
        if let Some(previous) = &self.scene {
            if (previous.focus, previous.unlocked, previous.review)
                != (scene.focus, scene.unlocked, scene.review)
            {
                self.opened = Some(now);
            }
            if previous.node != scene.node {
                self.node = Some(now);
            }
            mark_change(previous.balance, scene.balance, &mut self.balance, now);
            mark_change(previous.height, scene.height, &mut self.height, now);
            mark_change(previous.status, scene.status, &mut self.status, now);
        } else {
            self.opened = Some(now);
        }
        self.scene = Some(scene);

        if !app.motion {
            self.opened = None;
            self.balance = None;
            self.height = None;
            self.status = None;
            self.node = None;
        }
        FrameEffects {
            tick: app
                .motion
                .then(|| now.duration_since(started).as_millis() as usize / 40),
            entrance: fade(now, self.opened, Duration::from_millis(280)),
            balance: fade(now, self.balance, Duration::from_millis(720)),
            height: fade(now, self.height, Duration::from_millis(720)),
            status: fade(now, self.status, Duration::from_millis(850)),
            node: fade(now, self.node, Duration::from_millis(680)),
        }
    }
}

fn mark_change<T: Eq>(
    before: Option<T>,
    after: Option<T>,
    highlight: &mut Option<Instant>,
    now: Instant,
) {
    if before != after {
        *highlight = after.map(|_| now);
    }
}

fn fade(now: Instant, start: Option<Instant>, duration: Duration) -> u8 {
    let Some(start) = start else { return 0 };
    let remaining =
        1.0 - (now.duration_since(start).as_secs_f32() / duration.as_secs_f32()).min(1.0);
    (remaining * remaining * f32::from(u8::MAX)).round() as u8
}
