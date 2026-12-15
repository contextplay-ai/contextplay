//! Coordinate key enrollment and rotation across API and worker processes.
use super::*;
use std::collections::BTreeMap;
use tokio_postgres::GenericClient;

type Bindings = BTreeMap<String, keys::Resolved>;

/// A live process holds a shared session lock. Each connection takes its own
/// lock before reading the pins, so losing the guard cannot race a publication.
pub(super) struct Guard {
    session: Client,
    bindings: Bindings,
}

impl Guard {
    pub(super) fn new(session: Client, bindings: Bindings) -> Self {
        Self { session, bindings }
    }

    /// Recheck a guarded connection without recursively acquiring session locks.
    pub(super) fn ensure_live(&self) -> Result<()> {
        ensure!(
            !self.session.is_closed(),
            "Restart after losing the team key session"
        );
        Ok(())
    }

    pub(super) async fn check(&self, db: &Client) -> Result<()> {
        self.ensure_live()?;
        for (scope, key) in &self.bindings {
            share(db, scope).await?;
            ensure!(key.matches(db, scope).await?, "Team key binding changed");
        }
        Ok(())
    }
}

async fn share(db: &impl GenericClient, scope: &str) -> Result<()> {
    let acquired: bool = db.query_one(
        "SELECT pg_try_advisory_lock_shared(hashtextextended('contextplay.keys:' || $1::text, 0))",
        &[&scope],
    ).await?.get(0);
    ensure!(acquired, "Team key rotation in progress");
    Ok(())
}

/// The startup transaction serializes first enrollment, all key changes and
/// identity changes. Unchanged versions need no project row lock.
pub(super) async fn bind(
    tx: &Transaction<'_>,
    bindings: &Bindings,
    members: &[Access],
    objects: &Path,
) -> Result<()> {
    for (scope, key) in bindings {
        if !key.matches(tx, scope).await? {
            let idle:bool = tx.query_one(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('contextplay.keys:' || $1::text, 0))",
                &[&scope],
            ).await?.get(0);
            ensure!(
                idle,
                "Team key in use. Stop the API and worker processes before rotation"
            );
            tx.execute(
                "INSERT INTO cp_projects(scope) VALUES ($1) ON CONFLICT DO NOTHING",
                &[&scope],
            )
            .await?;
            let snapshot: Option<String> = tx
                .query_one(
                    "SELECT object_id FROM cp_projects WHERE scope=$1 FOR UPDATE",
                    &[&scope],
                )
                .await?
                .get(0);
            let member = members
                .iter()
                .find(|m| m.scope == *scope)
                .context("No team member for key binding")?;
            // Authenticate actual state before establishing a durable pin for a
            // legacy tenant. Verify again during rotation and after a restore.
            authenticate_state(tx, member, objects, snapshot.as_deref())
                .await
                .context("Could not authenticate existing tenant data")?;
            key.bind(tx, scope).await?;
        }
        share(tx, scope).await?;
    }
    Ok(())
}

pub(super) async fn authenticate_state(
    tx: &Transaction<'_>,
    member: &Access,
    objects: &Path,
    snapshot: Option<&str>,
) -> Result<()> {
    if let Some(id) = snapshot {
        let path = objects.join(Uuid::parse_str(id)?.to_string());
        let data = tokio::fs::read(path).await?;
        member.open(id, &data)?;
    }
    // A newly created tenant may have queued work and receipts before the
    // first project snapshot. Authenticate a representative of each class.
    if let Some(row) = tx
        .query_opt(
            "SELECT id, request, result FROM cp_jobs WHERE scope=$1 ORDER BY id LIMIT 1",
            &[&member.scope],
        )
        .await?
    {
        let id: &str = row.get(0);
        member.open(&format!("job:{id}"), row.get(1))?;
        if let Some(data) = row.get::<_, Option<&[u8]>>(2) {
            member.open(&format!("result:{id}"), data)?;
        }
    }
    if let Some(row)=tx.query_opt(
        "SELECT actor, request_key, response FROM cp_requests WHERE scope=$1 ORDER BY actor,request_key LIMIT 1",
        &[&member.scope],
    ).await? {
        let actor:&str=row.get(0);
        let key:&str=row.get(1);
        let purpose=json!(["receipt",actor,key]).to_string();
        member.open(&purpose,row.get(2))?;
    }
    Ok(())
}
