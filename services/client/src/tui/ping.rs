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
    pending: HashMap<String, Status>,
    jobs: JoinSet<(String, Status)>,
    next: Instant,
}

impl PingChecks {
    pub fn new() -> Self {
        Self {
            status: HashMap::new(),
            pending: HashMap::new(),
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

    pub fn fastest(&self, endpoints: &[String], active: Option<usize>) -> Option<usize> {
        endpoints
            .iter()
            .enumerate()
            .filter_map(|(index, endpoint)| match self.status(endpoint) {
                Status::Online(latency) => Some((index, latency)),
                Status::Checking | Status::Offline => None,
            })
            .min_by_key(|&(index, latency)| (latency, Some(index) != active))
            .map(|(index, _)| index)
    }

    pub fn refresh_now(&mut self, endpoints: &[String]) {
        self.jobs = JoinSet::new();
        self.pending.clear();
        self.status
            .retain(|endpoint, _| endpoints.contains(endpoint));
        self.next = Instant::now();
    }

    pub fn update(&mut self, endpoints: &[String]) -> bool {
        while let Some(result) = self.jobs.try_join_next() {
            if let Ok((endpoint, status)) = result {
                self.pending.insert(endpoint, status);
            }
        }
        if !self.jobs.is_empty() {
            return false;
        }
        // Publish a complete round so selection compares measurements from the same probe.
        let changed = !self.pending.is_empty();
        self.status.extend(self.pending.drain());
        let now = Instant::now();
        if now >= self.next {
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fastest_ignores_unavailable_nodes_and_keeps_active_node_on_ties() {
        let nodes = ["checking", "offline", "slow", "fast", "tie"].map(String::from);
        let mut ping = PingChecks::new();
        assert_eq!(ping.fastest(&nodes, Some(0)), None);

        ping.status.insert(nodes[1].clone(), Status::Offline);
        for (index, millis) in [(2, 40), (3, 10), (4, 10)] {
            ping.status.insert(
                nodes[index].clone(),
                Status::Online(Duration::from_millis(millis)),
            );
        }

        assert_eq!(ping.fastest(&nodes, Some(2)), Some(3));
        assert_eq!(ping.fastest(&nodes, Some(4)), Some(4));

        ping.status.insert(nodes[3].clone(), Status::Offline);
        assert_eq!(ping.fastest(&nodes, Some(3)), Some(4));
    }
}
