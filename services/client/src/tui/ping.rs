use crate::pmwallet_proto::{GetBalanceRequest, node_service_client::NodeServiceClient};
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};
use tokio::task::JoinSet;

const REFRESH: Duration = Duration::from_secs(3);
const TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Clone, Copy)]
pub(super) enum Status {
    Checking,
    Online(Duration),
    Offline,
}

pub(super) struct PingChecks {
    status: HashMap<String, Status>,
    jobs: JoinSet<(String, Status)>,
    next: Instant,
}

impl PingChecks {
    pub fn new() -> Self {
        Self {
            status: HashMap::new(),
            jobs: JoinSet::new(),
            next: Instant::now(),
        }
    }

    pub fn status(&self, endpoint: &str) -> Status {
        self.status
            .get(endpoint)
            .copied()
            .unwrap_or(Status::Checking)
    }

    pub fn refresh_now(&mut self, endpoints: &[String]) {
        self.jobs.abort_all();
        self.status
            .retain(|endpoint, _| endpoints.contains(endpoint));
        self.next = Instant::now();
    }

    pub fn update(&mut self, endpoints: &[String]) -> bool {
        let mut changed = false;
        while let Some(result) = self.jobs.try_join_next() {
            if let Ok((endpoint, status)) = result
                && endpoints.contains(&endpoint)
            {
                self.status.insert(endpoint, status);
                changed = true;
            }
        }
        let now = Instant::now();
        if self.jobs.is_empty() && now >= self.next {
            self.next = now + REFRESH;
            for endpoint in endpoints.iter().cloned() {
                self.jobs.spawn(async move {
                    let started = Instant::now();
                    let check = tokio::time::timeout(TIMEOUT, async {
                        let mut node = NodeServiceClient::connect(endpoint.clone()).await.ok()?;
                        // Probe the public gRPC service without sending the user's wallet address.
                        node.get_balance(GetBalanceRequest {
                            address: vec![0; 32],
                        })
                        .await
                        .ok()
                    })
                    .await;
                    let status = if matches!(check, Ok(Some(_))) {
                        Status::Online(started.elapsed())
                    } else {
                        Status::Offline
                    };
                    (endpoint, status)
                });
            }
        }
        changed
    }
}
