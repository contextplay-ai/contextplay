//! Resource isolation before body extraction. Only the authenticated project
//! is allowed to select its own slot. Durable quota lives in the transaction.
use super::*;
use std::time::Duration;
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

#[derive(Clone, serde::Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Policy {
    pub enabled: bool,
    pub split: bool,
    pub epoch: u64,
    pub replaces: BTreeMap<String, String>,
    pub batches_per_minute: i64,
    pub events_per_minute: i64,
    pub bytes_per_minute: i64,
    pub snapshot_bytes: i64,
    pub batch_bytes: usize,
    pub batch_events: usize,
    pub concurrent: usize,
    pub per_tenant: usize,
    pub body_timeout_ms: u64,
    pub authority_timeout_ms: u64,
    pub lock_timeout_ms: u64,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            enabled: false,
            split: false,
            epoch: 1,
            replaces: BTreeMap::new(),
            batches_per_minute: 120,
            events_per_minute: 1200,
            bytes_per_minute: 8388608,
            snapshot_bytes: 67108864,
            batch_bytes: 262144,
            batch_events: 128,
            concurrent: 8,
            per_tenant: 2,
            body_timeout_ms: 2000,
            authority_timeout_ms: 750,
            lock_timeout_ms: 250,
        }
    }
}

impl Policy {
    /// Fail closed on a stalled live authority read. Never hold the project
    /// row indefinitely waiting on a grant mount during capture or publication.
    pub(super) async fn authority<T: Default>(&self, read: impl Future<Output = T>) -> T {
        if self.enabled {
            tokio::time::timeout(Duration::from_millis(self.authority_timeout_ms), read)
                .await
                .unwrap_or_default()
        } else {
            read.await
        }
    }

    pub(super) fn validate(&self, dedicated: bool) -> Result<()> {
        ensure!(
            !dedicated || self.split,
            "The collect command requires collector.split"
        );
        ensure!(
            self.enabled || (!self.split && self.epoch == 1 && self.replaces.is_empty()),
            "Collector split and pinning require collector.enabled"
        );
        ensure!(
            (1..=9_007_199_254_740_991).contains(&self.epoch)
                && (1..=1_000_000).contains(&self.batches_per_minute)
                && (1..=128_000_000).contains(&self.events_per_minute)
                && (1..=1_i64 << 40).contains(&self.bytes_per_minute)
                && (1..=1_i64 << 34).contains(&self.snapshot_bytes)
                && (1..=1_048_576).contains(&self.batch_bytes)
                && (1..=128).contains(&self.batch_events)
                && (1..=1024).contains(&self.concurrent)
                && (1..=self.concurrent).contains(&self.per_tenant)
                && (1..=1000).contains(&self.authority_timeout_ms)
                && (1..=60_000).contains(&self.body_timeout_ms)
                && (1..=30_000).contains(&self.lock_timeout_ms),
            "Invalid collector limits"
        );
        Ok(())
    }
}

/// Same decoded route classification for listeners, service objectives and writes.
pub(super) fn is_capture(post: bool, path: &str) -> bool {
    post && (path == "events:batch"
        || matches!(
            path.split('/').collect::<Vec<_>>().as_slice(),
            ["platform","workflows",id,"events:batch"|"observations"] if !id.is_empty()
        ))
}

pub(super) struct Gate {
    pub dedicated: bool,
    total: Arc<Semaphore>,
    projects: BTreeMap<String, Arc<Semaphore>>,
}

impl Gate {
    pub(super) fn new(p: &Policy, members: &[Access], dedicated: bool) -> Self {
        let mut projects = BTreeMap::new();
        for member in members {
            projects
                .entry(member.scope.clone())
                .or_insert_with(|| Arc::new(Semaphore::new(p.per_tenant)));
        }
        Self {
            dedicated,
            total: Arc::new(Semaphore::new(p.concurrent)),
            projects,
        }
    }
    pub(super) fn enter(
        &self,
        scope: &str,
    ) -> Option<(OwnedSemaphorePermit, OwnedSemaphorePermit)> {
        let tenant = self.projects.get(scope)?.clone().try_acquire_owned().ok()?;
        let global = self.total.clone().try_acquire_owned().ok()?;
        Some((tenant, global))
    }
}

pub(super) fn busy() -> Reply {
    (
        StatusCode::TOO_MANY_REQUESTS,
        json!({"code":"COLLECTOR_BUSY","message":"Capture capacity is busy. Retry the same batch and key later.","retry_after_seconds":1}),
    )
}

pub(super) fn oversized() -> Response {
    error(
        StatusCode::PAYLOAD_TOO_LARGE,
        "COLLECTOR_BATCH_LIMIT",
        "Reduce the encoded batch size or event count",
    )
}

/// Authenticate and reserve capacity before polling a single frame. Hyper does
/// not decode compression here. Reject even a second, conflicting encoding.
pub(super) async fn read(
    p: &Policy,
    headers: &HeaderMap,
    body: Body,
) -> std::result::Result<Bytes, Response> {
    if headers
        .get_all("content-encoding")
        .iter()
        .any(|v| !v.as_bytes().eq_ignore_ascii_case(b"identity"))
    {
        return Err(error(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "COLLECTOR_ENCODING",
            "Send uncompressed JSON",
        ));
    }
    if headers
        .get("content-length")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<u64>().ok())
        .is_some_and(|n| n > p.batch_bytes as u64)
    {
        return Err(oversized());
    }
    match tokio::time::timeout(
        Duration::from_millis(p.body_timeout_ms),
        to_bytes(body, p.batch_bytes),
    )
    .await
    {
        Err(_) => Err(error(
            StatusCode::REQUEST_TIMEOUT,
            "COLLECTOR_BODY_TIMEOUT",
            "The capture upload exceeded its deadline",
        )),
        Ok(Err(_)) => Err(oversized()),
        Ok(Ok(bytes)) => Ok(bytes),
    }
}

pub(super) fn storage_limit() -> Reply {
    (
        StatusCode::PAYLOAD_TOO_LARGE,
        json!({"code":"COLLECTOR_STORAGE_LIMIT","message":"The encrypted project and receipts exceed the collection budget. Contact the project operator before retrying."}),
    )
}

/// Derive usage under the serialized project lock. Restores, erasure and
/// non-capture writes can all change receipt sizes independently of intake.
pub(super) async fn receipt_bytes(tx: &Transaction<'_>, scope: &str) -> Result<i64> {
    Ok(tx.query_one("SELECT coalesce(sum(octet_length(response)),0)::bigint FROM cp_requests WHERE scope=$1",&[&scope]).await?.get(0))
}

/// Combine the active pointer and all receipt sizes in a single statement.
/// An old file can disappear during publication. Never imply free space on error.
pub(super) async fn storage(
    team: &Team,
    tx: &Transaction<'_>,
    scope: &str,
    v: &mut Value,
) -> Result<()> {
    let limit = v["limits"]["snapshot_bytes"]
        .as_u64()
        .context("Missing collector size policy")?;
    for _ in 0..2 {
        let row = tx
            .query_one(
                "SELECT object_id,(SELECT coalesce(sum(octet_length(response)),0)::bigint
            FROM cp_requests WHERE scope=$1) FROM cp_projects WHERE scope=$1",
                &[&scope],
            )
            .await?;
        let size = if let Some(id) = row.get::<_, Option<String>>(0) {
            let path = team
                .settings
                .objects
                .join(Uuid::parse_str(&id)?.to_string());
            match tokio::fs::metadata(path).await {
                Ok(meta) if meta.is_file() => meta.len(),
                _ => continue,
            }
        } else {
            0
        };
        let receipts = u64::try_from(row.get::<_, i64>(1))?;
        v["receipt_bytes"] = json!(receipts);
        v["snapshot_bytes"] = json!(size);
        v["available_bytes"] = json!(limit.saturating_sub(size).saturating_sub(receipts));
        return Ok(());
    }
    v["storage_unavailable"] = json!(true);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn stalled_authority_grants_no_session_or_reviewers() {
        let policy = Policy {
            enabled: true,
            authority_timeout_ms: 5,
            ..Policy::default()
        };
        let session: Option<identity::Session> = policy.authority(std::future::pending()).await;
        let reviewers: Option<std::collections::BTreeSet<String>> =
            policy.authority(std::future::pending()).await;
        assert!(session.is_none() && reviewers.is_none());
        assert!(!policy.authority(std::future::pending::<bool>()).await);
        assert_eq!(
            policy.authority(async { Some("current") }).await,
            Some("current")
        );
    }

    #[test]
    fn only_capture_posts() {
        for path in [
            "events:batch",
            "platform/workflows/x/events:batch",
            "platform/workflows/x/observations",
        ] {
            assert!(is_capture(true, path));
            assert!(!is_capture(false, path));
        }
        for path in [
            "runtime/x/acknowledgements",
            "platform/workflows//observations",
            "platform/workflows/x/telemetry",
            "platform/workflows/x/branches/observations",
            "jobs",
            "events:batch/",
        ] {
            assert!(!is_capture(true, path));
        }
    }

    #[test]
    fn reject_unbounded_and_unenrolled_listeners() {
        let mut p = Policy::default();
        assert!(p.validate(true).is_err());
        p.split = true;
        assert!(p.validate(false).is_err());
        p.enabled = true;
        assert!(p.validate(true).is_ok());
        p.per_tenant = p.concurrent + 1;
        assert!(p.validate(false).is_err());
    }
}
