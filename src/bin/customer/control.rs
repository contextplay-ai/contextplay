//! Metadata-only control state for one customer-worker scope.
use super::wire::*;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS customer_policy (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    policy_sha256 TEXT NOT NULL,
    last_time INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS customer_workers (
    actor TEXT PRIMARY KEY,
    session TEXT NOT NULL UNIQUE,
    last_seen INTEGER NOT NULL,
    inventory TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customer_jobs (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    actor TEXT NOT NULL,
    submit_key TEXT NOT NULL,
    task TEXT NOT NULL,
    task_sha256 TEXT NOT NULL,
    policy_expires_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    worker TEXT,
    session TEXT,
    attempt_id TEXT UNIQUE,
    expires_at INTEGER,
    result TEXT,
    code TEXT,
    UNIQUE(actor, submit_key)
);
CREATE INDEX IF NOT EXISTS customer_jobs_queue ON customer_jobs(state,seq);
CREATE INDEX IF NOT EXISTS customer_jobs_policy_deadline ON customer_jobs(state,policy_expires_at);
CREATE INDEX IF NOT EXISTS customer_jobs_leases ON customer_jobs(state,worker,session,expires_at);";

type Reply = (u16, Value);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Enroll {
    inventory: Inventory,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Session {
    session: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Complete {
    session: String,
    job_id: String,
    attempt_id: String,
    result: Outcome,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Fail {
    session: String,
    job_id: String,
    attempt_id: String,
    code: FailureCode,
}

#[derive(Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
enum FailureCode {
    Denied,
    ExecutionFailed,
    Deadline,
}

impl FailureCode {
    fn code(self) -> &'static str {
        match self {
            Self::Denied => "DENIED",
            Self::ExecutionFailed => "EXECUTION_FAILED",
            Self::Deadline => "DEADLINE",
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Submit {
    key: String,
    task: Task,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Job {
    job_id: String,
}

fn uuid(value: &str) -> bool {
    Uuid::parse_str(value).is_ok_and(|id| id.hyphenated().to_string() == value)
}

fn rejected(status: u16, code: &'static str) -> Reply {
    (status, json!({"code":code}))
}

fn parse<T: serde::de::DeserializeOwned>(body: &Value) -> Option<T> {
    serde_json::from_value(body.clone()).ok()
}

enum Action {
    Enroll(Inventory),
    Heartbeat(Session),
    Pull(Session),
    Complete(Complete),
    Fail(Fail),
    Submit(Submit),
    Cancel(Job),
    Status(Job),
}

impl Action {
    fn parse(op: &str, body: &Value) -> Option<Self> {
        Some(match op {
            "enroll" => Self::Enroll(parse::<Enroll>(body)?.inventory),
            "heartbeat" => Self::Heartbeat(parse::<Session>(body).filter(|x| uuid(&x.session))?),
            "pull" => Self::Pull(parse::<Session>(body).filter(|x| uuid(&x.session))?),
            "complete" => Self::Complete(
                parse::<Complete>(body)
                    .filter(|x| uuid(&x.session) && uuid(&x.job_id) && uuid(&x.attempt_id))?,
            ),
            "fail" => Self::Fail(
                parse::<Fail>(body)
                    .filter(|x| uuid(&x.session) && uuid(&x.job_id) && uuid(&x.attempt_id))?,
            ),
            "submit" => Self::Submit(parse::<Submit>(body).filter(|x| uuid(&x.key))?),
            "cancel" => Self::Cancel(parse::<Job>(body).filter(|x| uuid(&x.job_id))?),
            "status" => Self::Status(parse::<Job>(body).filter(|x| uuid(&x.job_id))?),
            _ => return None,
        })
    }
}

/// Create the ledger or require its existing immutable operator policy pin.
pub(super) fn initialize(db: &mut Connection, cfg: &Policy) -> Result<()> {
    db.busy_timeout(std::time::Duration::from_secs(3))?;
    let pin = digest(cfg)?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute_batch(SCHEMA)?;
    let orphaned: bool = tx.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM customer_policy)
         AND (EXISTS(SELECT 1 FROM customer_workers) OR EXISTS(SELECT 1 FROM customer_jobs))",
        [],
        |row| row.get(0),
    )?;
    ensure!(
        !orphaned,
        "Customer control records have no durable policy pin"
    );
    tx.execute(
        "INSERT OR IGNORE INTO customer_policy(singleton,policy_sha256) VALUES (1,?)",
        [&pin],
    )?;
    ensure!(
        pinned(&tx)?.0 == pin,
        "Customer control policy differs from the durable pin"
    );
    tx.commit()?;
    Ok(())
}

fn pinned(tx: &Transaction<'_>) -> Result<(String, i64)> {
    Ok(tx.query_row(
        "SELECT policy_sha256,last_time FROM customer_policy WHERE singleton=1",
        [],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?)
}

fn status(tx: &Transaction<'_>, actor: &str, id: &str) -> Result<Reply> {
    let row = tx
        .query_row(
            "SELECT state,attempts,result,code FROM customer_jobs WHERE id=? AND actor=?",
            params![id, actor],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, u32>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<String>>(3)?,
                ))
            },
        )
        .optional()?;
    let Some((state, attempts, result, code)) = row else {
        return Ok(rejected(404, "NOT_FOUND"));
    };
    let outcome = result
        .map(|text| serde_json::from_str::<Outcome>(&text))
        .transpose()?;
    let mut data = json!({"job_id":id,"state":state,"attempts":attempts,"result":outcome});
    if let Some(code) = code {
        data["code"] = json!(code);
    }
    Ok((200, data))
}

fn cancel(tx: &Transaction<'_>, actor: &str, id: &str) -> Result<Reply> {
    tx.execute(
        "UPDATE customer_jobs
         SET state='cancelled', worker=NULL,session=NULL,attempt_id=NULL,expires_at=NULL
         WHERE id=? AND actor=? AND state IN ('queued','running')",
        params![id, actor],
    )?;
    status(tx, actor, id)
}

fn expire_policy(tx: &Transaction<'_>, now: i64) -> Result<()> {
    tx.execute(
        "UPDATE customer_jobs SET state='failed',code='DEADLINE',
             worker=NULL,session=NULL,attempt_id=NULL,expires_at=NULL
         WHERE state IN ('queued','running') AND policy_expires_at<=?",
        [now],
    )?;
    Ok(())
}

/// Revoke a lease before making its job eligible for another offline attempt.
fn revoke(tx: &Transaction<'_>, cfg: &Policy, now: i64, reenrolling: Option<&str>) -> Result<()> {
    tx.execute(
        "UPDATE customer_jobs
         SET state=CASE WHEN attempts < ?1 THEN 'queued' ELSE 'failed' END,
             code=CASE WHEN attempts < ?1 THEN NULL ELSE 'ATTEMPTS_EXHAUSTED' END,
             worker=NULL,session=NULL,attempt_id=NULL,expires_at=NULL
         WHERE state='running' AND (
             expires_at<=?2 OR worker=?3 OR NOT EXISTS (
                 SELECT 1 FROM customer_workers w
                 WHERE w.actor=customer_jobs.worker AND w.session=customer_jobs.session
                 AND w.last_seen>?4
             )
         )",
        params![
            cfg.max_attempts,
            now,
            reenrolling,
            now - i64::from(cfg.heartbeat_seconds)
        ],
    )?;
    Ok(())
}

fn enroll(
    tx: &Transaction<'_>,
    cfg: &Policy,
    actor: &str,
    inventory: Inventory,
    now: i64,
) -> Result<Reply> {
    if cfg.workers.get(actor) != Some(&inventory) {
        return Ok(rejected(403, "INVENTORY_DENIED"));
    }
    revoke(tx, cfg, now, Some(actor))?;
    let session = Uuid::new_v4().to_string();
    tx.execute(
        "INSERT INTO customer_workers(actor,session,last_seen,inventory) VALUES(?,?,?,?)
         ON CONFLICT(actor) DO UPDATE SET session=excluded.session,last_seen=excluded.last_seen,
                                          inventory=excluded.inventory",
        params![actor, session, now, serde_json::to_string(&inventory)?],
    )?;
    Ok((
        200,
        json!({"session":session,"heartbeat_seconds":cfg.heartbeat_seconds}),
    ))
}

fn live_inventory(
    tx: &Transaction<'_>,
    cfg: &Policy,
    actor: &str,
    session: &str,
    now: i64,
) -> Result<Option<Inventory>> {
    let stored: Option<String> = tx
        .query_row(
            "SELECT inventory FROM customer_workers WHERE actor=? AND session=? AND last_seen>?",
            params![actor, session, now - i64::from(cfg.heartbeat_seconds)],
            |row| row.get(0),
        )
        .optional()?;
    let inventory = stored.map(|text| serde_json::from_str(&text)).transpose()?;
    Ok(inventory.filter(|value| cfg.workers.get(actor) == Some(value)))
}

fn heartbeat(tx: &Transaction<'_>, actor: &str, session: &str, now: i64) -> Result<Reply> {
    tx.execute(
        "UPDATE customer_workers SET last_seen=? WHERE actor=? AND session=?",
        params![now, actor, session],
    )?;
    let mut statement = tx.prepare(
        "SELECT attempt_id FROM customer_jobs
         WHERE state='running' AND worker=? AND session=? ORDER BY seq",
    )?;
    let active = statement
        .query_map(params![actor, session], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok((200, json!({"active":active})))
}

fn submit(
    tx: &Transaction<'_>,
    cfg: &Policy,
    actor: &str,
    input: Submit,
    now: i64,
) -> Result<Reply> {
    if !cfg.tasks.contains(&input.task) {
        return Ok(rejected(403, "TASK_DENIED"));
    }
    let task_sha256 = digest(&input.task)?;
    let old: Option<(String, String)> = tx
        .query_row(
            "SELECT id,task_sha256 FROM customer_jobs WHERE actor=? AND submit_key=?",
            params![actor, input.key],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if let Some((id, hash)) = old {
        return Ok(if hash == task_sha256 {
            (202, json!({"job_id":id,"state":"queued"}))
        } else {
            rejected(409, "SUBMISSION_CONFLICT")
        });
    }
    if input.task.policy_expires_at <= now {
        return Ok(rejected(403, "TASK_DENIED"));
    }
    let count: u32 = tx.query_row("SELECT count(*) FROM customer_jobs", [], |row| row.get(0))?;
    if count >= cfg.max_jobs {
        return Ok(rejected(429, "QUEUE_CAPACITY"));
    }
    let id = Uuid::new_v4().to_string();
    tx.execute(
        "INSERT INTO customer_jobs(id,actor,submit_key,task,task_sha256,policy_expires_at,state)
         VALUES(?,?,?,?,?,?,'queued')",
        params![
            id,
            actor,
            input.key,
            serde_json::to_string(&input.task)?,
            task_sha256,
            input.task.policy_expires_at
        ],
    )?;
    Ok((202, json!({"job_id":id,"state":"queued"})))
}

fn pull(
    tx: &Transaction<'_>,
    cfg: &Policy,
    actor: &str,
    session: &str,
    inventory: &Inventory,
    now: i64,
) -> Result<Reply> {
    let none = || (200, json!({"grant":null}));
    let (total, used): (u32, u32) = tx.query_row(
        "SELECT count(*),count(*) FILTER (WHERE worker=?) FROM customer_jobs WHERE state='running'",
        [actor],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if total >= cfg.max_running || used >= inventory.slots {
        return Ok(none());
    }
    let mut statement = tx.prepare(
        "SELECT id,task,attempts,task_sha256,policy_expires_at FROM customer_jobs
         WHERE state='queued' AND attempts < ? ORDER BY seq LIMIT ?",
    )?;
    let mut rows = statement.query(params![cfg.max_attempts, cfg.max_jobs])?;
    while let Some(row) = rows.next()? {
        let task: Task = serde_json::from_str(&row.get::<_, String>(1)?)?;
        ensure!(
            digest(&task)? == row.get::<_, String>(3)?
                && task.policy_expires_at == row.get::<_, i64>(4)?,
            "Customer task digest differs from its receipt"
        );
        if !inventory.supports(&task) {
            continue;
        }
        ensure!(
            cfg.tasks.contains(&task),
            "Customer queue task differs from the durable policy"
        );
        let id: String = row.get(0)?;
        let attempts: u32 = row.get(2)?;
        let grant = Grant {
            audience: actor.to_owned(),
            session: session.to_owned(),
            job_id: id,
            attempt_id: Uuid::new_v4().to_string(),
            attempt: attempts + 1,
            issued_at: now,
            expires_at: (now + i64::from(cfg.lease_seconds)).min(task.policy_expires_at),
            task,
        };
        tx.execute(
            "UPDATE customer_jobs
             SET state='running',attempts=?,worker=?,session=?,attempt_id=?,expires_at=?
             WHERE id=? AND state='queued' AND attempts=?",
            params![
                grant.attempt,
                actor,
                session,
                grant.attempt_id,
                grant.expires_at,
                grant.job_id,
                attempts
            ],
        )?;
        return Ok((200, json!({"grant":grant})));
    }
    Ok(none())
}

enum ResultKind {
    Completed(Outcome),
    Failed(FailureCode),
}

fn finish(
    tx: &Transaction<'_>,
    actor: &str,
    session: &str,
    job: &str,
    attempt: &str,
    result: ResultKind,
    now: i64,
) -> Result<Reply> {
    let row = tx
        .query_row(
            "SELECT state,task,result,task_sha256,policy_expires_at FROM customer_jobs
         WHERE id=? AND worker=? AND session=? AND attempt_id=? AND expires_at>?
         AND state IN ('running','completed')",
            params![job, actor, session, attempt, now],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, i64>(4)?,
                ))
            },
        )
        .optional()?;
    let Some((state, task, old, pinned_task, policy_expires_at)) = row else {
        return Ok(rejected(409, "STALE_ATTEMPT"));
    };
    let task: Task = serde_json::from_str(&task)?;
    ensure!(
        digest(&task)? == pinned_task && task.policy_expires_at == policy_expires_at,
        "Customer task digest differs from its receipt"
    );
    let (next, outcome, code) = match result {
        ResultKind::Completed(outcome) => {
            if !is_digest(&outcome.request_sha256)
                || !is_digest(&outcome.response_sha256)
                || outcome.policy != task.policy
                || outcome.calls != task.max_calls
                || outcome.tools != 0
                || outcome.writes != 0
            {
                return Ok(rejected(422, "OUTCOME_DENIED"));
            }
            ("completed", Some(serde_json::to_string(&outcome)?), None)
        }
        ResultKind::Failed(code) => ("failed", None, Some(code.code())),
    };
    if state == "completed" {
        return Ok(if next == "completed" && old == outcome {
            (200, json!({"state":"completed"}))
        } else {
            rejected(409, "STALE_ATTEMPT")
        });
    }
    let changed = tx.execute(
        "UPDATE customer_jobs SET state=?1,result=?2,code=?3
         WHERE id=?4 AND worker=?5 AND session=?6 AND attempt_id=?7 AND expires_at>?8
         AND state='running'",
        params![next, outcome, code, job, actor, session, attempt, now],
    )?;
    ensure!(
        changed == 1,
        "Customer attempt fence changed inside its transaction"
    );
    Ok((200, json!({"state":next})))
}

fn commit_deadline(
    tx: &Transaction<'_>,
    cfg: &Policy,
    actor: &str,
    action: &Action,
    now: i64,
) -> Result<Option<(i64, &'static str)>> {
    let heartbeat = i64::from(cfg.heartbeat_seconds);
    let (session, ceiling) = match action {
        Action::Enroll(_) => return Ok(Some((now + heartbeat, "STALE_SESSION"))),
        Action::Submit(input) => {
            let exists: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM customer_jobs WHERE actor=? AND submit_key=?)",
                params![actor, input.key],
                |row| row.get(0),
            )?;
            return Ok((!exists).then_some((input.task.policy_expires_at, "TASK_DENIED")));
        }
        Action::Heartbeat(session) => (&session.session, i64::MAX),
        Action::Pull(session) => (&session.session, now + i64::from(cfg.lease_seconds)),
        Action::Complete(body) => {
            return attempt_deadline(
                tx,
                actor,
                &body.session,
                &body.job_id,
                &body.attempt_id,
                heartbeat,
            );
        }
        Action::Fail(body) => {
            return attempt_deadline(
                tx,
                actor,
                &body.session,
                &body.job_id,
                &body.attempt_id,
                heartbeat,
            );
        }
        _ => return Ok(None),
    };
    let last: Option<i64> = tx
        .query_row(
            "SELECT last_seen FROM customer_workers WHERE actor=? AND session=?",
            params![actor, session],
            |row| row.get(0),
        )
        .optional()?;
    Ok(last.map(|last| ((last + heartbeat).min(ceiling), "STALE_SESSION")))
}

fn attempt_deadline(
    tx: &Transaction<'_>,
    actor: &str,
    session: &str,
    job: &str,
    attempt: &str,
    heartbeat: i64,
) -> Result<Option<(i64, &'static str)>> {
    let deadline: Option<i64> = tx
        .query_row(
            "SELECT min(j.expires_at,j.policy_expires_at,w.last_seen+?)
         FROM customer_jobs j JOIN customer_workers w ON w.actor=j.worker AND w.session=j.session
         WHERE j.id=? AND j.worker=? AND j.session=? AND j.attempt_id=?",
            params![heartbeat, job, actor, session, attempt],
            |row| row.get(0),
        )
        .optional()?;
    Ok(deadline.map(|time| (time, "STALE_ATTEMPT")))
}

/// Apply a pre-authenticated request with a server timestamp and one atomic ledger transaction.
pub(super) fn apply(
    db: &mut Connection,
    cfg: &Policy,
    actor: &str,
    op: &str,
    body: &Value,
    now: i64,
) -> Result<Reply> {
    apply_with_clock(db, cfg, actor, op, body, now, super::clock)
}

fn apply_with_clock(
    db: &mut Connection,
    cfg: &Policy,
    actor: &str,
    op: &str,
    body: &Value,
    now: i64,
    clock: impl FnOnce() -> Result<i64>,
) -> Result<Reply> {
    let Some(action) = Action::parse(op, body) else {
        return Ok(rejected(400, "INVALID_INPUT"));
    };
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (pin, last) = pinned(&tx)?;
    ensure!(
        pin == digest(cfg)?,
        "Customer control policy differs from the durable pin"
    );
    let upper = i64::MAX - i64::from(cfg.lease_seconds.max(cfg.heartbeat_seconds));
    if now < last || now > upper {
        return Ok(rejected(503, "CLOCK_UNAVAILABLE"));
    }
    tx.execute(
        "UPDATE customer_policy SET last_time=? WHERE singleton=1",
        [now],
    )?;
    expire_policy(&tx, now)?;
    revoke(&tx, cfg, now, None)?;
    let deadline = commit_deadline(&tx, cfg, actor, &action, now)?;
    tx.execute_batch("SAVEPOINT customer_operation")?;
    let mut reply = match action {
        Action::Enroll(inventory) => enroll(&tx, cfg, actor, inventory, now)?,
        Action::Submit(input) => submit(&tx, cfg, actor, input, now)?,
        Action::Cancel(job) => cancel(&tx, actor, &job.job_id)?,
        Action::Status(job) => status(&tx, actor, &job.job_id)?,
        Action::Heartbeat(session) => {
            if live_inventory(&tx, cfg, actor, &session.session, now)?.is_some() {
                heartbeat(&tx, actor, &session.session, now)?
            } else {
                rejected(409, "STALE_SESSION")
            }
        }
        Action::Pull(session) => match live_inventory(&tx, cfg, actor, &session.session, now)? {
            Some(inventory) => pull(&tx, cfg, actor, &session.session, &inventory, now)?,
            None => rejected(409, "STALE_SESSION"),
        },
        Action::Complete(body) => {
            if live_inventory(&tx, cfg, actor, &body.session, now)?.is_some() {
                finish(
                    &tx,
                    actor,
                    &body.session,
                    &body.job_id,
                    &body.attempt_id,
                    ResultKind::Completed(body.result),
                    now,
                )?
            } else {
                rejected(409, "STALE_ATTEMPT")
            }
        }
        Action::Fail(body) => {
            if live_inventory(&tx, cfg, actor, &body.session, now)?.is_some() {
                finish(
                    &tx,
                    actor,
                    &body.session,
                    &body.job_id,
                    &body.attempt_id,
                    ResultKind::Failed(body.code),
                    now,
                )?
            } else {
                rejected(409, "STALE_ATTEMPT")
            }
        }
    };
    let final_time = clock()?;
    let refused = if final_time < now || final_time > upper {
        Some(rejected(503, "CLOCK_UNAVAILABLE"))
    } else if (200..300).contains(&reply.0) {
        deadline
            .and_then(|(bound, code)| {
                (final_time >= bound)
                    .then(|| rejected(if code == "TASK_DENIED" { 403 } else { 409 }, code))
            })
            .or_else(|| {
                reply.1["grant"]["expires_at"]
                    .as_i64()
                    .filter(|expires| final_time >= *expires)
                    .map(|_| rejected(409, "STALE_ATTEMPT"))
            })
    } else {
        None
    };
    if let Some(error) = refused {
        tx.execute_batch("ROLLBACK TO customer_operation")?;
        reply = error;
    }
    tx.execute_batch("RELEASE customer_operation")?;
    if final_time > now && final_time <= upper {
        expire_policy(&tx, final_time)?;
        tx.execute(
            "UPDATE customer_policy SET last_time=? WHERE singleton=1",
            [final_time],
        )?;
    }
    tx.commit()?;
    Ok(reply)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy() -> Policy {
        let inventory = Inventory {
            application: "a".repeat(64),
            cli: "b".repeat(64),
            framework: "fixture-v1".into(),
            codec: "json".into(),
            cpu: 2,
            memory_mb: 256,
            slots: 1,
        };
        let task = Task {
            application: inventory.application.clone(),
            cli: inventory.cli.clone(),
            framework: inventory.framework.clone(),
            codec: inventory.codec.clone(),
            cpu: 1,
            memory_mb: 128,
            artifact: "c".repeat(64),
            policy: "d".repeat(64),
            policy_expires_at: 1000,
            scope: "prompt".into(),
            compare: false,
            max_calls: 1,
        };
        let mut larger = task.clone();
        larger.memory_mb = 512;
        let mut larger_inventory = inventory.clone();
        larger_inventory.memory_mb = 512;
        Policy {
            tenant: "tenant".into(),
            project: "project".into(),
            region: "local".into(),
            workers: [("one".into(), inventory), ("two".into(), larger_inventory)].into(),
            tasks: vec![task, larger],
            heartbeat_seconds: 5,
            lease_seconds: 20,
            max_attempts: 2,
            max_running: 1,
            max_jobs: 3,
            authority: "e".repeat(64),
        }
    }

    fn call(
        db: &mut Connection,
        cfg: &Policy,
        actor: &str,
        op: &str,
        body: Value,
        now: i64,
        expected: u16,
    ) -> Value {
        let (status, result) =
            apply_with_clock(db, cfg, actor, op, &body, now, || Ok(now)).unwrap();
        assert_eq!(status, expected, "{actor} {op}: {result}");
        result
    }

    fn enroll_worker(db: &mut Connection, cfg: &Policy, worker: &str, now: i64) -> Value {
        let result = call(
            db,
            cfg,
            worker,
            "enroll",
            json!({"inventory":cfg.workers[worker]}),
            now,
            200,
        );
        json!({"session":result["session"]})
    }

    fn submit_job(db: &mut Connection, cfg: &Policy, index: usize) -> Value {
        let result = call(
            db,
            cfg,
            "owner",
            "submit",
            json!({"key":Uuid::new_v4().to_string(),"task":cfg.tasks[index]}),
            100,
            202,
        );
        json!({"job_id":result["job_id"]})
    }

    fn completion(grant: &Value) -> Value {
        json!({
            "session":grant["session"], "job_id":grant["job_id"], "attempt_id":grant["attempt_id"],
            "result":{"request_sha256":"1".repeat(64),"response_sha256":"2".repeat(64),
                      "policy":grant["task"]["policy"],"calls":grant["task"]["max_calls"],
                      "tools":0,"writes":0}
        })
    }

    #[test]
    fn compatible_fifo_caps_and_private_cancel() {
        let mut db = Connection::open_in_memory().unwrap();
        let cfg = policy();
        initialize(&mut db, &cfg).unwrap();
        let large = submit_job(&mut db, &cfg, 1);
        let small = submit_job(&mut db, &cfg, 0);
        let one = enroll_worker(&mut db, &cfg, "one", 100);
        let two = enroll_worker(&mut db, &cfg, "two", 100);
        let pulled = call(&mut db, &cfg, "one", "pull", one, 100, 200);
        assert_eq!(pulled["grant"]["job_id"], small["job_id"]);
        assert!(call(&mut db, &cfg, "two", "pull", two.clone(), 100, 200)["grant"].is_null());
        call(&mut db, &cfg, "others", "cancel", small.clone(), 100, 404);
        assert_eq!(
            call(&mut db, &cfg, "owner", "cancel", small, 100, 200)["state"],
            "cancelled"
        );
        call(
            &mut db,
            &cfg,
            "one",
            "complete",
            completion(&pulled["grant"]),
            100,
            409,
        );
        assert_eq!(
            call(&mut db, &cfg, "two", "pull", two, 100, 200)["grant"]["job_id"],
            large["job_id"]
        );
    }

    #[test]
    fn heartbeat_loss_revokes_before_retry_and_fences_late_attempt() {
        let mut db = Connection::open_in_memory().unwrap();
        let cfg = policy();
        initialize(&mut db, &cfg).unwrap();
        let job = submit_job(&mut db, &cfg, 0);
        let old = enroll_worker(&mut db, &cfg, "one", 100);
        let first = call(&mut db, &cfg, "one", "pull", old.clone(), 100, 200)["grant"].clone();
        call(&mut db, &cfg, "one", "heartbeat", old, 105, 409);
        let fresh = enroll_worker(&mut db, &cfg, "two", 105);
        let second = call(&mut db, &cfg, "two", "pull", fresh, 105, 200)["grant"].clone();
        assert_ne!(first["attempt_id"], second["attempt_id"]);
        assert_eq!(first["job_id"], second["job_id"]);
        assert_eq!(second["attempt"], 2);
        call(
            &mut db,
            &cfg,
            "one",
            "complete",
            completion(&first),
            105,
            409,
        );
        let state = call(&mut db, &cfg, "owner", "status", job, 110, 200);
        assert_eq!(state["code"], "ATTEMPTS_EXHAUSTED");
        assert_eq!(state["state"], "failed");
        assert!(state["result"].is_null());
    }

    #[test]
    fn fresh_completion_retries_and_reenrollment() {
        let mut db = Connection::open_in_memory().unwrap();
        let cfg = policy();
        initialize(&mut db, &cfg).unwrap();
        let done = submit_job(&mut db, &cfg, 0);
        let waiting = submit_job(&mut db, &cfg, 0);
        let one = enroll_worker(&mut db, &cfg, "one", 100);
        let first = call(&mut db, &cfg, "one", "pull", one.clone(), 100, 200)["grant"].clone();
        let complete = completion(&first);
        let mut wrong = complete.clone();
        wrong["result"]["tools"] = json!(1);
        call(&mut db, &cfg, "one", "complete", wrong, 100, 422);
        call(&mut db, &cfg, "one", "complete", complete.clone(), 101, 200);
        call(&mut db, &cfg, "one", "complete", complete.clone(), 102, 200);
        let second = call(&mut db, &cfg, "one", "pull", one.clone(), 102, 200)["grant"].clone();
        let reset = enroll_worker(&mut db, &cfg, "one", 103);
        call(&mut db, &cfg, "one", "complete", complete, 103, 409);
        call(
            &mut db,
            &cfg,
            "one",
            "complete",
            completion(&second),
            103,
            409,
        );
        let reopened = call(&mut db, &cfg, "one", "pull", reset, 103, 200);
        assert_eq!(reopened["grant"]["job_id"], waiting["job_id"]);
        assert_eq!(reopened["grant"]["attempt"], 2);
        assert_eq!(
            call(&mut db, &cfg, "owner", "status", done, 103, 200)["state"],
            "completed"
        );
    }

    #[test]
    fn restart_preserves_receipts_policy_pin_and_clock() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("control.sqlite3");
        let mut db = Connection::open(&path).unwrap();
        let cfg = policy();
        initialize(&mut db, &cfg).unwrap();
        let body = json!({"key":Uuid::new_v4().to_string(),"task":cfg.tasks[0]});
        let receipt = call(&mut db, &cfg, "owner", "submit", body.clone(), 100, 202);
        drop(db);
        let mut db = Connection::open(&path).unwrap();
        let mut drift = cfg.clone();
        drift.authority = "f".repeat(64);
        assert!(initialize(&mut db, &drift).is_err());
        initialize(&mut db, &cfg).unwrap();
        call(&mut db, &cfg, "owner", "submit", body.clone(), 99, 503);
        assert_eq!(
            call(&mut db, &cfg, "owner", "submit", body.clone(), 101, 202),
            receipt
        );
        let mut changed = body;
        changed["task"] = json!(cfg.tasks[1]);
        call(&mut db, &cfg, "owner", "submit", changed, 101, 409);
    }

    #[test]
    fn heartbeat_cannot_extend_a_grant_or_release_history_capacity() {
        let mut db = Connection::open_in_memory().unwrap();
        let mut cfg = policy();
        cfg.lease_seconds = 6;
        cfg.max_jobs = 1;
        initialize(&mut db, &cfg).unwrap();
        let job = submit_job(&mut db, &cfg, 0);
        let session = enroll_worker(&mut db, &cfg, "one", 100);
        let reply = call(&mut db, &cfg, "one", "pull", session.clone(), 100, 200);
        let first = &reply["grant"];
        let heartbeat = call(&mut db, &cfg, "one", "heartbeat", session.clone(), 104, 200);
        assert_eq!(heartbeat["active"], json!([first["attempt_id"]]));
        let body = completion(first);
        call(&mut db, &cfg, "one", "complete", body, 106, 409);
        let mut malformed = session.clone();
        malformed["payload"] = json!("unexpected");
        call(&mut db, &cfg, "one", "heartbeat", malformed, 106, 400);
        let fresh = call(&mut db, &cfg, "one", "pull", session, 106, 200);
        assert_eq!(fresh["grant"]["attempt"], 2);
        assert_eq!(first["expires_at"], 106);
        call(&mut db, &cfg, "owner", "cancel", job, 106, 200);
        call(
            &mut db,
            &cfg,
            "owner",
            "submit",
            json!({"key":Uuid::new_v4().to_string(),"task":cfg.tasks[0]}),
            106,
            429,
        );
    }

    #[test]
    fn final_clock_fences_completion_and_modified_tasks_are_rejected() {
        let mut db = Connection::open_in_memory().unwrap();
        let cfg = policy();
        initialize(&mut db, &cfg).unwrap();
        let job = submit_job(&mut db, &cfg, 0);
        let session = enroll_worker(&mut db, &cfg, "one", 100);
        let mut other_task = cfg.tasks[1].clone();
        other_task.memory_mb = 128;
        other_task.scope = "workflow".into();
        db.execute(
            "UPDATE customer_jobs SET task=?",
            [serde_json::to_string(&other_task).unwrap()],
        )
        .unwrap();
        assert!(
            apply_with_clock(&mut db, &cfg, "one", "pull", &session, 100, || Ok(100))
                .unwrap_err()
                .to_string()
                .contains("task digest")
        );
        db.execute(
            "UPDATE customer_jobs SET task=?",
            [serde_json::to_string(&cfg.tasks[0]).unwrap()],
        )
        .unwrap();
        let started = call(&mut db, &cfg, "one", "pull", session.clone(), 100, 200);
        let body = completion(&started["grant"]);
        assert_eq!(
            apply_with_clock(&mut db, &cfg, "one", "complete", &body, 104, || Ok(105)).unwrap(),
            rejected(409, "STALE_ATTEMPT")
        );
        call(&mut db, &cfg, "one", "complete", body, 104, 503);
        let status = call(&mut db, &cfg, "owner", "status", job, 105, 200);
        assert_eq!(status["state"], "queued");
        assert_eq!(status["result"], Value::Null);
    }

    #[test]
    fn policy_cutoff_rejects_new_admission_and_terminally_expires_existing_jobs() {
        let mut db = Connection::open_in_memory().unwrap();
        let mut cfg = policy();
        cfg.tasks[0].policy_expires_at = 103;
        initialize(&mut db, &cfg).unwrap();
        let body = json!({"key":Uuid::new_v4().to_string(),"task":cfg.tasks[0]});
        let receipt = call(&mut db, &cfg, "owner", "submit", body.clone(), 100, 202);
        let queued = submit_job(&mut db, &cfg, 0);
        let session = enroll_worker(&mut db, &cfg, "one", 100);
        let started = call(&mut db, &cfg, "one", "pull", session.clone(), 101, 200);
        assert_eq!(started["grant"]["expires_at"], 103);
        let completion = completion(&started["grant"]);
        let mut new = body.clone();
        new["key"] = json!(Uuid::new_v4().to_string());
        assert_eq!(
            apply_with_clock(&mut db, &cfg, "owner", "submit", &new, 102, || Ok(103)).unwrap(),
            rejected(403, "TASK_DENIED")
        );
        assert_eq!(
            call(&mut db, &cfg, "owner", "submit", body, 103, 202),
            receipt
        );
        call(&mut db, &cfg, "owner", "submit", new, 103, 403);
        call(&mut db, &cfg, "one", "complete", completion, 103, 409);
        for job in [json!({"job_id":receipt["job_id"]}), queued] {
            let status = call(&mut db, &cfg, "owner", "status", job, 103, 200);
            assert_eq!(status["state"], "failed");
            assert_eq!(status["code"], "DEADLINE");
        }
        assert!(call(&mut db, &cfg, "one", "pull", session, 103, 200)["grant"].is_null());
    }
}
