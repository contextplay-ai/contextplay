//! Offline continuity check across all witnessed campaigns sharing a quota authority.

use crate::{
    postgres,
    protocol::{Code, Policy, Postgres, Response, Storage, hash, private_file, private_parent},
    witness::Witness,
};
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::HashMap,
    fs::File,
    io::Read,
    path::{Path, PathBuf},
    time::Duration,
};
use tokio_postgres::{IsolationLevel, NoTls};

const MAX_CAMPAIGNS: usize = 1024;
const MAX_INVENTORY: u64 = 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    config: PathBuf,
    sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inventory {
    campaigns: Vec<Entry>,
}

pub(crate) fn verify(path: &Path, expected: &str) -> Response {
    let invalid = Code::InvalidConfig;
    let path = private_parent(path, invalid)?;
    private_file(&path, invalid)?;
    let mut bytes = Vec::new();
    File::open(&path)
        .map_err(|_| invalid)?
        .take(MAX_INVENTORY + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| invalid)?;
    if bytes.len() as u64 > MAX_INVENTORY || hash(&bytes) != expected {
        return Err(Code::PolicyMismatch);
    }
    let inventory: Inventory = serde_yaml::from_slice(&bytes).map_err(|_| invalid)?;
    if !(1..=MAX_CAMPAIGNS).contains(&inventory.campaigns.len()) {
        return Err(invalid);
    }
    let mut policies = HashMap::new();
    let mut authority: Option<Postgres> = None;
    for entry in inventory.campaigns {
        let (policy, storage) = Policy::load(
            &path.parent().ok_or(invalid)?.join(entry.config),
            Some(&entry.sha256),
        )?;
        let Storage::Postgres(pg) = storage else {
            return Err(invalid);
        };
        if pg.witness_dir.is_none() || pg.quota_sha256.is_none() {
            return Err(invalid);
        }
        if authority.as_ref().is_some_and(|first| first != &pg) {
            return Err(Code::PolicyMismatch);
        }
        authority = Some(pg);
        if policies
            .insert(policy.fingerprint.clone(), policy)
            .is_some()
        {
            return Err(invalid);
        }
    }
    let pg = authority.ok_or(invalid)?;
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| Code::StorageError)?
        .block_on(async {
            tokio::time::timeout(Duration::from_secs(30), check_snapshot(&pg, policies))
                .await
                .map_err(|_| Code::StorageError)?
        })
}

async fn check_snapshot(pg: &Postgres, mut policies: HashMap<String, Policy>) -> Response {
    let (mut client, connection) = postgres::connection_config(pg).connect(NoTls).await?;
    let _connection = tokio::spawn(connection);
    let tx = client
        .build_transaction()
        .read_only(true)
        .isolation_level(IsolationLevel::RepeatableRead)
        .start()
        .await?;
    postgres::validate_authority(&tx, pg).await?;
    let count = policies.len();
    let rows = tx
        .query(
            "SELECT id, fingerprint, tenant, project, workflow, campaign
         FROM contextplay_dispatch.campaigns ORDER BY id LIMIT $1",
            &[&(count as i64 + 1)],
        )
        .await?;
    if rows.len() != count {
        return Err(Code::PolicyMismatch);
    }
    for row in rows {
        let policy = policies
            .remove(&row.try_get::<_, String>(1)?)
            .ok_or(Code::PolicyMismatch)?;
        let f = &policy.fields;
        for (column, value) in [&f.tenant, &f.project, &f.workflow, &f.campaign]
            .into_iter()
            .enumerate()
        {
            if row.try_get::<_, String>(column + 2)? != *value {
                return Err(Code::PolicyMismatch);
            }
        }
        // Drop rolls back the local transaction. Never advance a witness during a drill.
        let witness = Witness::open(&policy, pg, false)?;
        postgres::verify_checkpoint(&tx, &witness, row.try_get(0)?).await?;
    }
    tx.commit().await?;
    Ok(json!({"ok":true,"state":"checkpoints_verified","campaigns":count}))
}
