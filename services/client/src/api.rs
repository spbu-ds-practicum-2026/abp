use crate::keychain::public_key;
use crate::pmwallet_proto::node_service_client::NodeServiceClient;
use crate::pmwallet_proto::{
    GetBalanceRequest, GetBalanceResponse, GetTransactionStatusRequest,
    GetTransactionStatusResponse, PrepareTransactionRequest, SubmitTransactionRequest,
};
use crate::transaction::{address, sign_transaction};
use prost::Message;
use ring::signature::Ed25519KeyPair;
use std::{error::Error, future::Future, io, path::Path, time::Duration};
use tonic::{Code, Response, Status, transport::Channel};

pub type ClientError = Box<dyn Error + Send + Sync>;
const NODE_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Clone)]
pub struct NodeClient {
    pub nodes: Vec<String>,
    pub report_failures: bool,
}

impl NodeClient {
    pub async fn balance(
        &self,
        key: &Ed25519KeyPair,
    ) -> Result<(GetBalanceResponse, &str), ClientError> {
        let request = GetBalanceRequest {
            address: address(key),
        };
        let (response, index) = call_nodes(
            &self.nodes,
            self.report_failures,
            request,
            |mut client, request| async move { client.get_balance(request).await },
        )
        .await?;
        Ok((response, &self.nodes[index]))
    }

    pub async fn status(&self, txid: String) -> Result<GetTransactionStatusResponse, ClientError> {
        let request = GetTransactionStatusRequest { tx_id: txid };
        let (response, _) = call_nodes(
            &self.nodes,
            self.report_failures,
            request,
            |mut client, request| async move { client.get_transaction_status(request).await },
        )
        .await?;
        Ok(response)
    }

    pub async fn send(
        &self,
        key: &Ed25519KeyPair,
        recipient: &str,
        amount: u64,
    ) -> Result<String, ClientError> {
        self.send_with_saved(key, recipient, amount, None).await
    }

    pub async fn send_with_saved(
        &self,
        key: &Ed25519KeyPair,
        recipient: &str,
        amount: u64,
        saved: Option<&Path>,
    ) -> Result<String, ClientError> {
        let recipient = recipient_address(recipient)?;
        let request = PrepareTransactionRequest {
            sender_public_key: public_key(key).to_vec(),
            recipient_address: recipient.clone(),
            amount,
        };
        let (prepared, index) = call_nodes(
            &self.nodes,
            self.report_failures,
            request,
            |mut client, request| async move { client.prepare_transaction(request).await },
        )
        .await?;
        let unsigned = prepared.unsigned_transaction.ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "node did not return an unsigned transaction",
            )
        })?;
        let request = SubmitTransactionRequest {
            signed_transaction: Some(sign_transaction(unsigned, key, &recipient, amount)?),
        };
        if let Some(path) = saved {
            let signed = request.signed_transaction.as_ref().unwrap();
            std::fs::write(path, signed.encode_to_vec())?;
        }
        let (submitted, _) = call_nodes(
            &self.nodes[index..],
            self.report_failures,
            request,
            |mut client, request| async move { client.submit_transaction(request).await },
        )
        .await?;
        Ok(submitted.tx_id)
    }

    pub async fn submit_saved(&self, path: &Path) -> Result<String, ClientError> {
        let signed_transaction =
            crate::pmwallet_proto::Transaction::decode(std::fs::read(path)?.as_slice())?;
        let request = SubmitTransactionRequest {
            signed_transaction: Some(signed_transaction),
        };
        let (response, _) = call_nodes(
            &self.nodes,
            self.report_failures,
            request,
            |mut client, request| async move { client.submit_transaction(request).await },
        )
        .await?;
        Ok(response.tx_id)
    }
}

pub fn recipient_address(value: &str) -> io::Result<String> {
    if value.len() != 64 || !value.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "expected a 64-digit hexadecimal recipient address",
        ));
    }
    Ok(value.to_ascii_lowercase())
}

async fn call_nodes<Request, Reply, Call, CallFuture>(
    nodes: &[String],
    report_failures: bool,
    request: Request,
    call: Call,
) -> Result<(Reply, usize), ClientError>
where
    Request: Clone,
    Call: Fn(NodeServiceClient<Channel>, Request) -> CallFuture,
    CallFuture: Future<Output = Result<Response<Reply>, Status>>,
{
    let mut last_error = None;
    for (index, endpoint) in nodes.iter().enumerate() {
        let attempt = async {
            let client = NodeServiceClient::connect(endpoint.clone())
                .await
                .map_err(|error| Status::unavailable(error.to_string()))?;
            call(client, request.clone()).await
        };
        let failure = match tokio::time::timeout(NODE_TIMEOUT, attempt).await {
            Ok(Ok(response)) => return Ok((response.into_inner(), index)),
            Ok(Err(status))
                if matches!(status.code(), Code::Unavailable | Code::DeadlineExceeded) =>
            {
                status.to_string()
            }
            Ok(Err(status)) => return Err(status.into()),
            Err(_) => format!("request timed out after {} seconds", NODE_TIMEOUT.as_secs()),
        };
        if report_failures {
            eprintln!("{endpoint}: {failure}");
        }
        last_error = Some(format!("{endpoint}: {failure}"));
    }

    Err(io::Error::other(
        last_error.unwrap_or_else(|| "specify at least one node with --node <endpoint>".into()),
    )
    .into())
}
