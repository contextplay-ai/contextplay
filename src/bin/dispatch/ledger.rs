//! Single-host SQLite ledger. A durable commit precedes every dispatch permit.

use crate::protocol::{
    self, Budget, Ceiling, Checked, Code, MAX_INTEGER, Policy, Proof, Request, Reservation,
    Response, Sqlite, Status, hash, new_permit,
};
use rusqlite::{
    Connection, OpenFlags, OptionalExtension, Row, Transaction, TransactionBehavior, params,
};
use serde_json::{Value, json};
use std::{
    ffi::OsString,
    fs,
    io::ErrorKind,
    path::Path,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use uuid::Uuid;

const SCHEMA_VERSION: i64 = 2;
const SCHEMA: &str = "
    PRAGMA main.user_version = 2;
    PRAGMA witness.user_version = 2;
    CREATE TABLE witness.checkpoint(
      singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
      nonce TEXT NOT NULL
    ) STRICT;
    CREATE TABLE ledger(
      singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
      fingerprint TEXT NOT NULL,
      checkpoint TEXT NOT NULL,
      latest_time INTEGER NOT NULL,
      calls INTEGER NOT NULL DEFAULT 0,
      admitted_tokens INTEGER NOT NULL DEFAULT 0,
      admitted_units INTEGER NOT NULL DEFAULT 0,
      committed_tokens INTEGER NOT NULL DEFAULT 0,
      committed_units INTEGER NOT NULL DEFAULT 0
    ) STRICT;
    CREATE TABLE runs(
      run_id TEXT PRIMARY KEY,
      scope TEXT NOT NULL,
      run_digest TEXT NOT NULL
    ) STRICT;
    CREATE TABLE attempts(
      sequence INTEGER PRIMARY KEY,
      intent TEXT NOT NULL UNIQUE,
      fence_hash TEXT NOT NULL,
      run_id TEXT NOT NULL REFERENCES runs(run_id),
      arm TEXT NOT NULL,
      step TEXT NOT NULL,
      visit INTEGER NOT NULL,
      request_digest TEXT NOT NULL,
      max_input INTEGER NOT NULL,
      max_output INTEGER NOT NULL,
      units INTEGER NOT NULL,
      expires_at INTEGER NOT NULL,
      state TEXT NOT NULL CHECK (state IN ('pending', 'uncertain', 'completed', 'absent')),
      actual_input INTEGER,
      actual_output INTEGER,
      actual_units INTEGER,
      evidence_digest TEXT UNIQUE,
      CHECK (
        (state IN ('pending', 'uncertain') AND actual_input IS NULL AND actual_output IS NULL AND actual_units IS NULL)
        OR
        (state IN ('completed', 'absent') AND actual_input IS NOT NULL AND actual_output IS NOT NULL AND actual_units IS NOT NULL)
      )
    ) STRICT;
    CREATE INDEX binding_attempts ON attempts(run_id, arm, step, visit, sequence DESC);
    CREATE INDEX run_attempts ON attempts(run_id, sequence);
    CREATE INDEX state_attempts ON attempts(state, sequence);
    CREATE INDEX attempt_deadlines ON attempts(expires_at) WHERE state = 'pending';
";

pub(crate) fn apply(policy: &Policy, files: &Sqlite, request: Request) -> Response {
    if matches!(request, Request::Init {}) {
        return initialize(policy, files);
    }
    if !exists(&files.database)? || !exists(&files.checkpoint)? {
        return Err(Code::LedgerMissing);
    }
    let mut connection = connect(files)?;
    let tx = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
    check_journal_mode(&tx)?;
    validate_checkpoint(&tx, policy)?;
    let changes_before = tx.total_changes();
    let latest_time: i64 = tx.query_row(
        "SELECT latest_time FROM ledger WHERE singleton = 1",
        [],
        |row| row.get(0),
    )?;
    let now = time()?;
    // Keep a backwards clock from resurrecting any observed or active lease.
    if now < latest_time {
        tx.execute(
            "UPDATE attempts SET state = 'uncertain' WHERE state = 'pending'",
            [],
        )?;
        commit(tx, changes_before)?;
        return Err(Code::StorageError);
    }
    if latest_time != now {
        tx.execute(
            "UPDATE ledger SET latest_time = ?1 WHERE singleton = 1",
            [now],
        )?;
    }
    tx.execute(
        "UPDATE attempts SET state = 'uncertain' WHERE state = 'pending' AND expires_at <= ?1",
        [now],
    )?;
    let result = match request {
        Request::Init {} => unreachable!(),
        Request::Reserve(reservation) => reserve(&tx, policy, now, &reservation),
        Request::Status(query) => status(&tx, &query),
        Request::Complete {
            intent,
            fence,
            input_tokens,
            output_tokens,
        } => complete(&tx, policy, &intent, &fence, (input_tokens, output_tokens)),
        Request::Uncertain { intent, fence } => {
            live_attempt(&tx, &intent, &fence).and_then(|_| mark_uncertain(&tx, &intent))
        }
        Request::Reconcile { proof, signature } => reconcile(&tx, policy, &proof, &signature),
    };
    // SQL failures roll back partial effects. Semantic refusals may fence a lease.
    if result == Err(Code::StorageError) {
        return result;
    }
    commit(tx, changes_before)?;
    result
}

fn validate_checkpoint(tx: &Transaction<'_>, policy: &Policy) -> Checked<()> {
    for statement in ["PRAGMA main.user_version", "PRAGMA witness.user_version"] {
        let version: i64 = tx.query_row(statement, [], |row| row.get(0))?;
        if version != SCHEMA_VERSION {
            return Err(Code::StorageError);
        }
    }
    let (fingerprint, checkpoint, witness): (String, String, String) = tx.query_row(
        "SELECT fingerprint, checkpoint, nonce FROM main.ledger
         JOIN witness.checkpoint USING (singleton) WHERE singleton = 1",
        [],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    if fingerprint != policy.fingerprint {
        return Err(Code::PolicyMismatch);
    }
    if checkpoint != witness {
        return Err(Code::StorageError);
    }
    Ok(())
}

fn commit(tx: Transaction<'_>, changes_before: u64) -> Checked<()> {
    if tx.total_changes() != changes_before {
        let checkpoint = Uuid::new_v4().to_string();
        tx.execute(
            "UPDATE main.ledger SET checkpoint = ?1 WHERE singleton = 1",
            [&checkpoint],
        )?;
        tx.execute(
            "UPDATE witness.checkpoint SET nonce = ?1 WHERE singleton = 1",
            [&checkpoint],
        )?;
    }
    tx.commit()?;
    Ok(())
}

fn time() -> Checked<i64> {
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| Code::StorageError)?
        .as_secs();
    i64::try_from(seconds)
        .ok()
        .filter(|n| *n <= MAX_INTEGER)
        .ok_or(Code::StorageError)
}

fn exists(path: &Path) -> Checked<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Err(_) => Err(Code::StorageError),
    }
}

pub(crate) fn check_store_file(path: &Path) -> Checked<()> {
    protocol::private_file(path, Code::StorageError)?;
    for suffix in ["-journal", "-wal", "-shm"] {
        let mut sidecar: OsString = path.as_os_str().into();
        sidecar.push(suffix);
        let sidecar = Path::new(&sidecar);
        match fs::symlink_metadata(sidecar) {
            Ok(_) => match protocol::private_file(sidecar, Code::StorageError) {
                Err(_)
                    if fs::symlink_metadata(sidecar)
                        .is_err_and(|e| e.kind() == ErrorKind::NotFound) => {}
                result => result?,
            },
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Err(_) => return Err(Code::StorageError),
        }
    }
    Ok(())
}

fn same_filesystem(first: &Path, second: &Path) -> Checked<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let device = |path| {
            fs::metadata(path)
                .map(|metadata| metadata.dev())
                .map_err(|_| Code::StorageError)
        };
        if device(first)? == device(second)? {
            return Ok(());
        }
    }
    let _ = (first, second);
    Err(Code::StorageError)
}

fn connect(files: &Sqlite) -> Checked<Connection> {
    check_store_file(&files.database)?;
    check_store_file(&files.checkpoint)?;
    same_filesystem(&files.database, &files.checkpoint)?;
    let connection = Connection::open_with_flags(
        &files.database,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    connection.busy_timeout(Duration::from_secs(5))?;
    connection.execute_batch("PRAGMA trusted_schema = OFF;")?;
    // The attached file inherits READ_WRITE + NOFOLLOW without CREATE.
    connection.execute(
        "ATTACH DATABASE ?1 AS witness",
        [files.checkpoint.to_str().ok_or(Code::StorageError)?],
    )?;
    connection.execute_batch(
        "PRAGMA main.synchronous = EXTRA; PRAGMA witness.synchronous = EXTRA;
         PRAGMA fullfsync = ON; PRAGMA foreign_keys = ON;",
    )?;
    Ok(connection)
}

fn check_journal_mode(tx: &Transaction<'_>) -> Checked<()> {
    // Check both files while the write locks prevent a concurrent mode change.
    for statement in ["PRAGMA main.journal_mode", "PRAGMA witness.journal_mode"] {
        let mode: String = tx.query_row(statement, [], |row| row.get(0))?;
        if mode != "delete" {
            return Err(Code::StorageError);
        }
    }
    Ok(())
}

#[cfg(unix)]
pub(crate) fn create_store(path: &Path) -> Checked<()> {
    use std::os::unix::fs::OpenOptionsExt;
    fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| match e.kind() {
            ErrorKind::AlreadyExists => Code::LedgerExists,
            _ => Code::StorageError,
        })?;
    Ok(())
}

fn initialize(policy: &Policy, files: &Sqlite) -> Response {
    #[cfg(unix)]
    {
        let database_dir = files.database.parent().ok_or(Code::StorageError)?;
        let checkpoint_dir = files.checkpoint.parent().ok_or(Code::StorageError)?;
        same_filesystem(database_dir, checkpoint_dir)?;
        if exists(&files.checkpoint)? || exists(&files.database)? {
            return Err(Code::LedgerExists);
        }
        // Claim the campaign first. A failed init keeps its marker and fails closed.
        create_store(&files.checkpoint)?;
        create_store(&files.database)?;
        for directory in [database_dir, checkpoint_dir] {
            fs::File::open(directory)
                .and_then(|dir| dir.sync_all())
                .map_err(|_| Code::StorageError)?;
        }
        let mut connection = connect(files)?;
        let tx = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        check_journal_mode(&tx)?;
        tx.execute_batch(SCHEMA)?;
        let checkpoint = Uuid::new_v4().to_string();
        tx.execute(
            "INSERT INTO main.ledger(singleton, fingerprint, checkpoint, latest_time) VALUES (1, ?1, ?2, ?3)",
            params![policy.fingerprint, checkpoint, time()?],
        )?;
        tx.execute(
            "INSERT INTO witness.checkpoint VALUES (1, ?1)",
            [&checkpoint],
        )?;
        tx.commit()?;
        Ok(json!({"ok": true, "state": "initialized"}))
    }
    #[cfg(not(unix))]
    {
        let _ = policy;
        Err(Code::InvalidConfig)
    }
}

fn reserve(tx: &Transaction<'_>, policy: &Policy, now: i64, request: &Reservation) -> Response {
    if request.provider != policy.fields.provider
        || request.model != policy.fields.model
        || request.endpoint != policy.fields.endpoint
    {
        return Err(Code::PolicyMismatch);
    }
    if let Some((scope, digest)) = tx
        .query_row(
            "SELECT scope, run_digest FROM runs WHERE run_id = ?1",
            [&request.run_id],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?
        && (scope != request.scope.as_str() || digest != request.run_digest)
    {
        return Err(Code::RunMismatch);
    }
    if let Some((digest, max_input, max_output, state)) = tx
        .query_row(
            "SELECT request_digest, max_input, max_output, state FROM attempts
         WHERE run_id = ?1 AND arm = ?2 AND step = ?3 AND visit = ?4
         ORDER BY sequence DESC LIMIT 1",
            params![
                request.run_id,
                request.arm.as_str(),
                request.step,
                request.visit
            ],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, String>(3)?,
                ))
            },
        )
        .optional()?
    {
        if digest != request.request_digest
            || max_input != request.max_input_tokens
            || max_output != request.max_output_tokens
        {
            return Err(Code::RequestMismatch);
        }
        if state != "absent" {
            return Err(Code::DispatchBlocked);
        }
    }

    let current = tx.query_row(
        "SELECT calls, admitted_tokens, admitted_units, committed_tokens, committed_units FROM ledger WHERE singleton = 1",
        [], |row| Ok(Budget {
            calls: row.get(0)?,
            admitted_tokens: row.get(1)?,
            admitted_units: row.get(2)?,
            committed_tokens: row.get(3)?,
            committed_units: row.get(4)?,
        }),
    )?;
    let (next, units) = current.reserve(policy, request)?;
    let (intent, fence, expires_at) = new_permit(now, policy)?;
    tx.execute(
        "INSERT INTO runs(run_id, scope, run_digest) VALUES (?1, ?2, ?3) ON CONFLICT(run_id) DO NOTHING",
        params![request.run_id, request.scope.as_str(), request.run_digest],
    )?;
    tx.execute(
        "INSERT INTO attempts(intent, fence_hash, run_id, arm, step, visit, request_digest, max_input, max_output, units, expires_at, state)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, 'pending')",
        params![intent, hash(&fence), request.run_id, request.arm.as_str(), request.step, request.visit,
                request.request_digest, request.max_input_tokens, request.max_output_tokens, units, expires_at],
    )?;
    tx.execute(
        "UPDATE ledger SET calls = ?1, admitted_tokens = ?2, admitted_units = ?3,
         committed_tokens = ?4, committed_units = ?5 WHERE singleton = 1",
        params![
            next.calls,
            next.admitted_tokens,
            next.admitted_units,
            next.committed_tokens,
            next.committed_units
        ],
    )?;
    Ok(json!({"ok": true, "intent": intent, "fence": fence, "expires_at": expires_at}))
}

impl Ceiling {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            input: row.get(0)?,
            output: row.get(1)?,
            units: row.get(2)?,
        })
    }
}

fn live_attempt(tx: &Transaction<'_>, intent: &str, fence: &str) -> Checked<Ceiling> {
    tx.query_row(
        "SELECT max_input, max_output, units FROM attempts WHERE intent = ?1 AND fence_hash = ?2 AND state = 'pending'",
        params![intent, hash(fence)],
        Ceiling::read,
    ).optional()?.ok_or(Code::StaleFence)
}

fn mark_uncertain(tx: &Transaction<'_>, intent: &str) -> Response {
    tx.execute(
        "UPDATE attempts SET state = 'uncertain' WHERE intent = ?1",
        [intent],
    )?;
    Ok(json!({"ok": true, "state": "uncertain"}))
}

fn complete(
    tx: &Transaction<'_>,
    policy: &Policy,
    intent: &str,
    fence: &str,
    usage: (i64, i64),
) -> Response {
    let ceiling = live_attempt(tx, intent, fence)?;
    if !ceiling.contains(usage) {
        mark_uncertain(tx, intent)?;
        return Err(Code::UsageMismatch);
    }
    settle(tx, policy, intent, &ceiling, usage, "completed", None)
}

fn reconcile(tx: &Transaction<'_>, policy: &Policy, proof: &Proof, signature: &str) -> Response {
    let evidence = policy.verify(proof, signature)?;
    if tx
        .query_row(
            "SELECT 1 FROM attempts WHERE evidence_digest = ?1",
            [&evidence],
            |_| Ok(()),
        )
        .optional()?
        .is_some()
    {
        return Err(Code::EvidenceReused);
    }
    let ceiling = tx.query_row(
        "SELECT max_input, max_output, units FROM attempts WHERE intent = ?1 AND state = 'uncertain'",
        [&proof.intent],
        Ceiling::read,
    ).optional()?.ok_or(Code::InvalidProof)?;
    let usage = (proof.input_tokens, proof.output_tokens);
    if !ceiling.contains(usage) {
        return Err(Code::UsageMismatch);
    }
    settle(
        tx,
        policy,
        &proof.intent,
        &ceiling,
        usage,
        proof.outcome.as_str(),
        Some(&evidence),
    )
}

fn settle(
    tx: &Transaction<'_>,
    policy: &Policy,
    intent: &str,
    ceiling: &Ceiling,
    (input, output): (i64, i64),
    state: &str,
    evidence: Option<&str>,
) -> Response {
    let (units, released_tokens, released_units) = ceiling.settlement(policy, (input, output))?;
    tx.execute(
        "UPDATE attempts SET state = ?1, actual_input = ?2, actual_output = ?3, actual_units = ?4,
         evidence_digest = ?5 WHERE intent = ?6",
        params![state, input, output, units, evidence, intent],
    )?;
    tx.execute(
        "UPDATE ledger SET committed_tokens = committed_tokens - ?1, committed_units = committed_units - ?2 WHERE singleton = 1",
        params![released_tokens, released_units],
    )?;
    Ok(json!({"ok": true, "state": state}))
}

fn status(tx: &Transaction<'_>, query: &Status) -> Response {
    let totals = tx.query_row(
        "SELECT COUNT(*),
         COALESCE(SUM(CASE WHEN state='pending' THEN max_input+max_output END),0),
         COALESCE(SUM(CASE WHEN state='pending' THEN units END),0),
         COALESCE(SUM(actual_input+actual_output),0),
         COALESCE(SUM(actual_units),0),
         COALESCE(SUM(CASE WHEN state='uncertain' THEN max_input+max_output END),0),
         COALESCE(SUM(CASE WHEN state='uncertain' THEN units END),0),
         COALESCE(SUM(max_input+max_output-actual_input-actual_output),0),
         COALESCE(SUM(units-actual_units),0)
         FROM attempts",
        [],
        |row| {
            Ok(json!({
                "attempts": row.get::<_, i64>(0)?,
                "reserved_tokens": row.get::<_, i64>(1)?,
                "reserved_units": row.get::<_, i64>(2)?,
                "consumed_tokens": row.get::<_, i64>(3)?,
                "consumed_units": row.get::<_, i64>(4)?,
                "pending_tokens": row.get::<_, i64>(5)?,
                "pending_units": row.get::<_, i64>(6)?,
                "released_tokens": row.get::<_, i64>(7)?,
                "released_units": row.get::<_, i64>(8)?,
            }))
        },
    )?;
    let mut attempts = Vec::<Value>::new();
    let limit = query.limit.unwrap_or(50) as usize;
    let mut next = None;
    let run_filter = if query.run_id.is_some() {
        " AND a.run_id = :run_id"
    } else {
        ""
    };
    let state_filter = if query.state.is_some() {
        " AND a.state = :state"
    } else {
        ""
    };
    let mut statement = tx.prepare(&format!(
        "SELECT a.sequence, a.run_id, a.intent, r.scope, a.arm, a.step, a.visit, a.state,
         a.expires_at, a.max_input, a.max_output, a.actual_input, a.actual_output, a.units,
         a.request_digest, r.run_digest
         FROM attempts a JOIN runs r USING (run_id)
         WHERE a.sequence > :after{run_filter}{state_filter}
         ORDER BY a.sequence LIMIT :limit",
    ))?;
    let after = query.after.unwrap_or_default();
    let take = (limit + 1) as i64;
    let mut params: Vec<(&str, &dyn rusqlite::ToSql)> = vec![(":after", &after), (":limit", &take)];
    if let Some(run_id) = &query.run_id {
        params.push((":run_id", run_id));
    }
    if let Some(state) = &query.state {
        params.push((":state", state));
    }
    let mut rows = statement.query(params.as_slice())?;
    while let Some(row) = rows.next()? {
        if attempts.len() == limit {
            return Ok(json!({"ok": true, "totals": totals, "attempts": attempts, "next": next}));
        }
        next = Some(row.get::<_, i64>(0)?);
        attempts.push(json!({
            "run_id": row.get::<_, String>(1)?,
            "intent": row.get::<_, String>(2)?,
            "scope": row.get::<_, String>(3)?,
            "arm": row.get::<_, String>(4)?,
            "step": row.get::<_, String>(5)?,
            "visit": row.get::<_, i64>(6)?,
            "state": row.get::<_, String>(7)?,
            "expires_at": row.get::<_, i64>(8)?,
            "max_input_tokens": row.get::<_, i64>(9)?,
            "max_output_tokens": row.get::<_, i64>(10)?,
            "input_tokens": row.get::<_, Option<i64>>(11)?,
            "output_tokens": row.get::<_, Option<i64>>(12)?,
            "units": row.get::<_, i64>(13)?,
            "request_digest": row.get::<_, String>(14)?,
            "run_digest": row.get::<_, String>(15)?,
        }));
    }
    Ok(json!({"ok": true, "totals": totals, "attempts": attempts, "next": null}))
}
