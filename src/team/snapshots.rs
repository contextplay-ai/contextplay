//! Durable publication intents and bounded collection of abandoned project files.

use super::*;
use std::{
    fs::{self, DirBuilder, File, OpenOptions, TryLockError},
    io::{ErrorKind, Write},
    time::Duration,
};

const CLEANUP_LIMIT: i64 = 32;

fn scope_key(scope: &str) -> String {
    format!("{:x}", Sha256::digest(scope.as_bytes()))
}

fn private_directory(path: &Path, recursive: bool) -> std::io::Result<()> {
    let mut directory = DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        directory.mode(0o700);
    }
    directory.recursive(recursive).create(path)
}

fn try_guard(directory: &Path, scope: &str) -> Result<Option<File>> {
    let locks = directory.join(".publication-locks");
    private_directory(&locks, true)?;
    let guard = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(locks.join(scope_key(scope)))?;
    match guard.try_lock() {
        Ok(()) => Ok(Some(guard)),
        Err(TryLockError::WouldBlock) => Ok(None),
        Err(TryLockError::Error(error)) => Err(error.into()),
    }
}

fn scratch_root(directory: &Path, scope: &str) -> PathBuf {
    directory.join(".execution-scratch").join(scope_key(scope))
}

pub(super) struct Publication {
    pub id: String,
    pub scratch: PathBuf,
    guard: Arc<File>,
}

impl Drop for Publication {
    fn drop(&mut self) {
        // The durable intent remains available if immediate deletion fails.
        let _ = fs::remove_dir_all(&self.scratch);
    }
}

/// Record the intent independently of the project transaction before creating files.
pub(super) async fn begin(team: &Team, scope: &str) -> Result<Publication> {
    let mut guard = None;
    for _ in 0..100 {
        guard = try_guard(&team.settings.objects, scope)?;
        if guard.is_some() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let guard = Arc::new(guard.context("Encrypted snapshot volume is still busy")?);
    let id = Uuid::new_v4().to_string();
    let registry = team.scoped(scope).await?;
    registry
        .execute(
            "INSERT INTO cp_snapshot_objects(object_id,scope,has_scratch) VALUES($1,$2,true)",
            &[&id, &scope],
        )
        .await?;

    let root = scratch_root(&team.settings.objects, scope);
    private_directory(&root, true)?;
    let scratch = root.join(&id);
    private_directory(&scratch, false)?;
    Ok(Publication { id, scratch, guard })
}

/// Write and flush an immutable blob. The caller retains the guard through the commit.
pub(super) async fn write(
    team: &Team,
    tx: &Transaction<'_>,
    operation: &Publication,
    scope: &str,
    previous: Option<&str>,
    bytes: Vec<u8>,
) -> Result<()> {
    if let Some(previous) = previous {
        // Adopt a live predecessor created before durable intents were introduced.
        tx.execute(
            "INSERT INTO cp_snapshot_objects(object_id,scope,has_scratch) VALUES($1,$2,false) ON CONFLICT DO NOTHING",
            &[&previous, &scope],
        ).await?;
    }
    let directory = team.settings.objects.clone();
    let id = operation.id.clone();
    let guard = operation.guard.clone();
    tokio::task::spawn_blocking(move || {
        // Keep the process guard owned by this task even if its caller is dropped.
        let mut out = OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(directory.join(id))?;
        out.write_all(&bytes)?;
        out.sync_all()?;
        File::open(directory)?.sync_all()?;
        drop(guard);
        Ok(())
    })
    .await?
}

fn remove_if_present(result: std::io::Result<()>) -> std::io::Result<()> {
    result.or_else(|error| {
        if error.kind() == ErrorKind::NotFound {
            Ok(())
        } else {
            Err(error)
        }
    })
}

/// Collect a finite batch. Both the project row and the file guard must be available.
pub(super) async fn recover(team: &Team, db: &mut Client, scopes: &[String]) -> Result<()> {
    let tx = db.transaction().await?;
    let mut admitted = Vec::new();
    for scope in scopes {
        if placement::eligible(team, &tx, scope).await? {
            admitted.push(scope);
        }
    }
    let projects = tx
        .query(
            "SELECT p.scope FROM cp_projects p WHERE p.scope=ANY($1) AND EXISTS (
            SELECT 1 FROM cp_snapshot_objects s WHERE s.scope=p.scope
            AND (s.has_scratch OR s.object_id IS DISTINCT FROM p.object_id)
        ) ORDER BY p.scope FOR NO KEY UPDATE OF p SKIP LOCKED LIMIT $2",
            &[&admitted, &CLEANUP_LIMIT],
        )
        .await?;
    let mut remaining = CLEANUP_LIMIT;
    for row in projects {
        let scope: String = row.get(0);
        team.check_placement(&tx, &scope).await?;
        let Some(guard) = try_guard(&team.settings.objects, &scope)? else {
            continue;
        };
        let objects: Vec<(String, bool, bool)> = tx.query(
            "SELECT s.object_id,s.has_scratch, EXISTS (SELECT 1 FROM cp_projects p WHERE p.object_id=s.object_id) AS live
            FROM cp_snapshot_objects s WHERE s.scope=$1 AND
            (s.has_scratch OR NOT EXISTS (SELECT 1 FROM cp_projects p WHERE p.object_id=s.object_id))
            ORDER BY s.created,s.object_id LIMIT $2",
            &[&scope, &remaining],
        ).await?.iter().map(|row| (row.get(0), row.get(1), row.get(2))).collect();
        remaining -= objects.len() as i64;
        if !objects.is_empty() {
            let directory = team.settings.objects.clone();
            let scratch = scratch_root(&directory, &scope);
            let (collected, active) = tokio::task::spawn_blocking(move || -> Result<_> {
                let mut collected = Vec::new();
                let mut active = Vec::new();
                for (id, has_scratch, live) in objects {
                    ensure!(
                        Uuid::parse_str(&id).is_ok_and(|uuid| uuid.to_string() == id),
                        "Invalid snapshot intent ID"
                    );
                    if has_scratch {
                        remove_if_present(fs::remove_dir_all(scratch.join(&id)))?;
                    }
                    if live {
                        active.push(id);
                    } else {
                        remove_if_present(fs::remove_file(directory.join(&id)))?;
                        collected.push(id);
                    }
                }
                remove_if_present(File::open(scratch).and_then(|dir| dir.sync_all()))?;
                File::open(directory)?.sync_all()?;
                drop(guard);
                Ok((collected, active))
            })
            .await??;
            tx.execute(
                "DELETE FROM cp_snapshot_objects WHERE scope=$1 AND object_id=ANY($2)",
                &[&scope, &collected],
            )
            .await?;
            tx.execute("UPDATE cp_snapshot_objects SET has_scratch=false WHERE scope=$1 AND object_id=ANY($2)", &[&scope, &active]).await?;
        }
        if remaining == 0 {
            break;
        }
    }
    for scope in admitted {
        team.check_placement(&tx, scope).await?;
    }
    tx.commit().await?;
    Ok(())
}
