//! Lease-fenced checkpoints for validated synthetic studies in the team queue.
use super::*;
use std::time::{Duration, Instant};

type StudyResult<T> = contextplay::Result<T>;

/// Match only the exact registered study routes.
pub(super) fn workflow(path: &str) -> Option<&str> {
    let mut parts = path.split('/');
    match (
        parts.next(),
        parts.next(),
        parts.next(),
        parts.next(),
        parts.next(),
    ) {
        (Some("platform"), Some("workflows"), Some(id), Some("experiments" | "optimize"), None)
            if !id.is_empty() =>
        {
            Some(id)
        }
        _ => None,
    }
}

fn maximum_wait(team: &Team) -> u64 {
    let renewal = team.settings.lease_seconds as u64 * 1000 / 3;
    team.config
        .worker
        .timeout_ms
        .min(renewal)
        .min(i32::MAX as u64)
}

async fn limit_wait(tx: &Transaction<'_>, ms: u64) -> Result<(), tokio_postgres::Error> {
    tx.batch_execute(&format!(
        "SET LOCAL statement_timeout={ms}; SET LOCAL lock_timeout={ms};
         SET LOCAL idle_in_transaction_session_timeout={ms}"
    ))
    .await
}

/// Terminal transitions erase page ciphertext in their existing job transaction.
pub(super) async fn cleanup(
    team: &Team,
    tx: &Transaction<'_>,
    scope: &str,
    job: &str,
) -> Result<()> {
    let ms = maximum_wait(team);
    tokio::time::timeout(Duration::from_millis(ms), async {
        limit_wait(tx, ms).await?;
        tx.execute(
            "DELETE FROM cp_study_pages WHERE scope=$1 AND job_id=$2",
            &[&scope, &job],
        )
        .await?;
        Ok::<(), tokio_postgres::Error>(())
    })
    .await??;
    Ok(())
}

pub(super) struct Journal {
    team: Arc<Team>,
    access: Access,
    job: String,
    fence: i64,
    workflow: String,
    runtime: tokio::runtime::Handle,
    started: Instant,
}

struct Cursor {
    pages: i64,
    reused: i64,
    bytes: i64,
}

fn failure(code: &'static str, message: &str) -> contextplay::Error {
    contextplay::Error {
        code,
        message: message.to_owned(),
    }
}

fn storage(_: tokio_postgres::Error) -> contextplay::Error {
    failure("STORAGE_ERROR", "Study storage is unavailable")
}

fn invalid() -> contextplay::Error {
    failure(
        "INVALID_STUDY_CHECKPOINT",
        "The study checkpoint is missing, incompatible or unreadable",
    )
}

fn lease_lost() -> contextplay::Error {
    failure("LEASE_LOST", "This attempt no longer owns its lease")
}

fn limit_exceeded() -> contextplay::Error {
    failure(
        "STUDY_CHECKPOINT_LIMIT",
        "The study checkpoint byte limit was exceeded",
    )
}

fn valid_page(report: &Value) -> bool {
    report.as_array().is_some_and(|arms| {
        !arms.is_empty() && arms.len() % 2 == 0 && arms.iter().all(Value::is_object)
    })
}

impl Journal {
    /// Capture the authenticated queued attempt while its project transaction is open.
    pub(super) fn new(
        team: &Arc<Team>,
        access: &Access,
        claim: &jobs::Claim,
        workflow: &str,
    ) -> Arc<Self> {
        Arc::new(Self {
            team: team.clone(),
            access: access.clone(),
            job: claim.id.clone(),
            fence: claim.fence,
            workflow: workflow.to_owned(),
            runtime: tokio::runtime::Handle::current(),
            started: Instant::now(),
        })
    }

    fn purpose(&self, label: &str, fields: Value) -> String {
        let policy = &self.team.config.platform;
        json!([
            "study-journal-v1",
            label,
            self.job,
            self.access.actor,
            self.workflow,
            policy.study_page_pairs,
            policy.study_checkpoint_bytes,
            fields
        ])
        .to_string()
    }

    async fn connect(&self) -> StudyResult<Client> {
        self.team
            .scoped(&self.access.scope)
            .await
            .map_err(|_| failure("STORAGE_ERROR", "Study storage is unavailable"))
    }

    // Bound server statements as well as the client. Dropping a waiting future
    // alone would leave a detached PostgreSQL connection holding the job lock.
    fn wait_ms(&self) -> StudyResult<u64> {
        let remaining = Duration::from_millis(self.team.config.worker.timeout_ms)
            .saturating_sub(self.started.elapsed())
            .as_millis() as u64;
        if remaining == 0 {
            return Err(failure("BUDGET_EXCEEDED", "Study runtime limit reached"));
        }
        Ok(remaining.min(maximum_wait(&self.team)))
    }

    fn run<T>(&self, task: impl Future<Output = StudyResult<T>>) -> StudyResult<T> {
        self.runtime.block_on(async {
            tokio::time::timeout(Duration::from_millis(self.wait_ms()?), task)
                .await
                .map_err(|_| failure("STORAGE_ERROR", "Study checkpoint operation timed out"))?
        })
    }

    async fn lock(&self, tx: &Transaction<'_>) -> StudyResult<Cursor> {
        let ms = self.wait_ms()?;
        limit_wait(tx, ms).await.map_err(storage)?;
        let a = &self.access;
        let row = tx
            .query_opt(
                "SELECT state,fence,study_pages,reused_pages,study_checkpoint_bytes,study_head
                 FROM cp_jobs WHERE scope=$1 AND id=$2 AND actor=$3
                 AND (platform_workflow=$4 OR platform_workflow IS NULL) FOR UPDATE",
                &[&a.scope, &self.job, &a.actor, &self.workflow],
            )
            .await
            .map_err(storage)?
            .ok_or_else(lease_lost)?;
        if row.get::<_, &str>(0) != "running" || row.get::<_, i64>(1) != self.fence {
            return Err(lease_lost());
        }
        // Check the live grant after waiting for the row lock. This holds only the job row.
        self.authorize().await?;
        self.current(tx).await?;
        let cursor = Cursor {
            pages: row.get::<_, Option<i64>>(2).unwrap_or(0),
            reused: row.get(3),
            bytes: row.get(4),
        };
        let head: Option<&[u8]> = row.get(5);
        let purpose = self.purpose("cursor", json!([cursor.pages, cursor.bytes]));
        match (cursor.pages, cursor.bytes, head) {
            (0, 0, None) => {}
            (pages, bytes, Some(head))
                if pages > 0 && bytes > 0 && a.open(&purpose, head).is_ok_and(|v| v.is_empty()) => {
            }
            _ => return Err(invalid()),
        }
        if !(0..=cursor.pages).contains(&cursor.reused) {
            return Err(invalid());
        }
        Ok(cursor)
    }

    async fn authorize(&self) -> StudyResult<()> {
        let a = &self.access;
        if !self.team.current(a, false).await {
            return Err(failure(
                "ACCESS_REVOKED",
                "Study authorization expired or was withdrawn",
            ));
        }
        if !a.can("replay") || !a.can("payload") || !self.team.permitted(a, &self.workflow).await {
            return Err(failure(
                "SOURCE_DENIED",
                "A current workflow source grant in this region is required",
            ));
        }
        Ok(())
    }

    async fn current(&self, tx: &Transaction<'_>) -> StudyResult<()> {
        let row = tx
            .query_opt(
                "SELECT 1 FROM cp_jobs WHERE scope=$1 AND id=$2 AND fence=$3
                 AND state='running' AND lease_until>clock_timestamp()",
                &[&self.access.scope, &self.job, &self.fence],
            )
            .await
            .map_err(storage)?;
        row.map(|_| ()).ok_or_else(lease_lost)
    }

    async fn load_page(&self, page: i64, identity: &str) -> StudyResult<Option<Value>> {
        let mut db = self.connect().await?;
        let tx = db.transaction().await.map_err(storage)?;
        let cursor = self.lock(&tx).await?;
        if page > cursor.pages {
            return Err(invalid());
        }
        let a = &self.access;
        let row = tx
            .query_opt(
                "SELECT CASE WHEN octet_length(checkpoint)<=$4::bigint THEN checkpoint END
                 FROM cp_study_pages WHERE scope=$1 AND job_id=$2 AND page=$3",
                &[&a.scope, &self.job, &page, &cursor.bytes],
            )
            .await
            .map_err(storage)?;
        let value = match (page == cursor.pages, row) {
            (true, None) => {
                // The page lookup can wait behind a database lock. Recheck before
                // allowing a fresh batch to consume any protected inputs.
                self.authorize().await?;
                None
            }
            (false, Some(row)) => {
                let ciphertext: Option<&[u8]> = row.get(0);
                let purpose = self.purpose("page", json!([page, identity]));
                let plaintext = a
                    .open(&purpose, ciphertext.ok_or_else(invalid)?)
                    .map_err(|_| invalid())?;
                let value: Value = serde_json::from_slice(&plaintext).map_err(|_| invalid())?;
                if !valid_page(&value) || page > cursor.reused {
                    return Err(invalid());
                }
                self.authorize().await?;
                let changed = tx
                    .execute(
                        "UPDATE cp_jobs SET reused_pages=greatest(reused_pages,$4)
                     WHERE scope=$1 AND id=$2 AND fence=$3 AND state='running'
                     AND lease_until>clock_timestamp()",
                        &[&a.scope, &self.job, &self.fence, &(page + 1)],
                    )
                    .await
                    .map_err(storage)?;
                if changed != 1 {
                    return Err(lease_lost());
                }
                Some(value)
            }
            _ => return Err(invalid()),
        };
        self.current(&tx).await?;
        self.team
            .commit_scoped(tx, &self.access.scope)
            .await
            .map_err(|_| failure("STORAGE_ERROR", "Study commit is unavailable"))?;
        Ok(value)
    }

    async fn save_page(&self, page: i64, identity: &str, report: &Value) -> StudyResult<()> {
        let mut db = self.connect().await?;
        let tx = db.transaction().await.map_err(storage)?;
        let cursor = self.lock(&tx).await?;
        if page != cursor.pages || !valid_page(report) {
            return Err(invalid());
        }
        let a = &self.access;
        let purpose = self.purpose("page", json!([page, identity]));
        let cap = self.team.config.platform.study_checkpoint_bytes;
        let plaintext = serde_json::to_vec(report).map_err(|_| invalid())?;
        // Avoid sealing large reports that already exceed the configured cumulative limit.
        if plaintext.len() > cap {
            return Err(limit_exceeded());
        }
        let ciphertext = a.seal(&purpose, &plaintext).map_err(|_| invalid())?;
        let next = page.checked_add(1).ok_or_else(invalid)?;
        let total = cursor
            .bytes
            .checked_add(ciphertext.len() as i64)
            .ok_or_else(limit_exceeded)?;
        let purpose = self.purpose("cursor", json!([next, total]));
        let head = a.seal(&purpose, &[]).map_err(|_| invalid())?;
        if usize::try_from(total)
            .ok()
            .and_then(|n| n.checked_add(head.len()))
            .is_none_or(|n| n > cap)
        {
            return Err(limit_exceeded());
        }
        let inserted = tx
            .execute(
                "INSERT INTO cp_study_pages(scope,job_id,page,checkpoint) VALUES($1,$2,$3,$4)
             ON CONFLICT DO NOTHING",
                &[&a.scope, &self.job, &page, &ciphertext],
            )
            .await
            .map_err(storage)?;
        if inserted != 1 {
            return Err(invalid());
        }
        // A slow insert must not allow either a revoked grant or expired lease to advance the cursor.
        self.authorize().await?;
        let changed = tx.execute(
            "UPDATE cp_jobs SET study_pages=$4,study_checkpoint_bytes=$5,study_head=$6
             WHERE scope=$1 AND id=$2 AND fence=$3 AND state='running' AND lease_until>clock_timestamp()",
            &[&a.scope, &self.job, &self.fence, &next, &total, &head],
        ).await.map_err(storage)?;
        if changed != 1 {
            return Err(lease_lost());
        }
        self.current(&tx).await?;
        self.team
            .commit_scoped(tx, &self.access.scope)
            .await
            .map_err(|_| failure("STORAGE_ERROR", "Study commit is unavailable"))?;
        Ok(())
    }

    async fn finish_pages(&self, pages: i64) -> StudyResult<()> {
        let mut db = self.connect().await?;
        let tx = db.transaction().await.map_err(storage)?;
        let cursor = self.lock(&tx).await?;
        let row = tx
            .query_one(
                "SELECT count(*),coalesce(sum(octet_length(checkpoint)),0),coalesce(max(page),-1)
             FROM cp_study_pages WHERE scope=$1 AND job_id=$2",
                &[&self.access.scope, &self.job],
            )
            .await
            .map_err(storage)?;
        if cursor.pages != pages
            || row.get::<_, i64>(0) != pages
            || row.get::<_, i64>(1) != cursor.bytes
            || row.get::<_, i64>(2) != pages - 1
        {
            return Err(invalid());
        }
        self.authorize().await?;
        self.current(&tx).await?;
        self.team
            .commit_scoped(tx, &self.access.scope)
            .await
            .map_err(|_| failure("STORAGE_ERROR", "Study commit is unavailable"))?;
        Ok(())
    }
}

impl contextplay::StudyJournal for Journal {
    fn load(&self, page: usize, identity: &str) -> StudyResult<Option<Value>> {
        self.run(self.load_page(i64::try_from(page).map_err(|_| invalid())?, identity))
    }

    fn save(&self, page: usize, identity: &str, report: &Value) -> StudyResult<()> {
        self.run(self.save_page(
            i64::try_from(page).map_err(|_| invalid())?,
            identity,
            report,
        ))
    }

    fn finish(&self, pages: usize) -> StudyResult<()> {
        self.run(self.finish_pages(i64::try_from(pages).map_err(|_| invalid())?))
    }
}
