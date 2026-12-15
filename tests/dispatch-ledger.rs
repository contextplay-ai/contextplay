//! Process-level testing of SQLite accounting, fencing and operator reconciliation.
#![cfg(unix)]

use base64::{Engine, engine::general_purpose::STANDARD};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

struct Campaign {
    _directory: tempfile::TempDir,
    config: PathBuf,
    database: PathBuf,
    signer: SigningKey,
}

impl Campaign {
    fn new(calls: i64, tokens: i64, units: i64, lease: i64) -> Self {
        let directory = tempfile::tempdir().unwrap();
        fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let config = directory.path().join("campaign.yaml");
        let database = directory.path().join("dispatch.sqlite3");
        fs::write(&config, format!(
            "database: dispatch.sqlite3\ntenant: local\nproject: tests\nworkflow: slides\ncampaign: synthetic\nprovider: ollama-loopback\nmodel: model:test\nendpoint: http://127.0.0.1:9999/api/chat\nmax_calls: {calls}\nmax_tokens: {tokens}\nmax_units: {units}\ninput_units_per_token: 3\noutput_units_per_token: 4\nlease_seconds: {lease}\nreconcile_key_env: TEST_DISPATCH_PUBLIC_KEY\n"
        )).unwrap();
        fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
        Self {
            _directory: directory,
            config,
            database,
            signer: SigningKey::from_bytes(&[7; 32]),
        }
    }

    fn spawn(&self) -> Child {
        Command::new(env!("CARGO_BIN_EXE_contextplay-dispatch"))
            .arg("--config")
            .arg(&self.config)
            .env(
                "TEST_DISPATCH_PUBLIC_KEY",
                STANDARD.encode(self.signer.verifying_key().to_bytes()),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    }

    fn start(&self, input: Value) -> Child {
        let mut child = self.spawn();
        submit(&mut child, &input);
        child
    }

    fn run(&self, input: Value) -> Value {
        output(self.start(input))
    }

    fn reconcile(
        &self,
        intent: &Value,
        evidence: &str,
        outcome: &str,
        input: i64,
        output: i64,
    ) -> Value {
        let proof = json!({
            "format": "contextplay.dispatch-reconciliation.v1",
            "tenant": "local", "project": "tests", "workflow": "slides", "campaign": "synthetic",
            "intent": intent, "evidence": evidence, "outcome": outcome,
            "input_tokens": input, "output_tokens": output,
        });
        let signature = self
            .signer
            .sign(&serde_json_canonicalizer::to_vec(&proof).unwrap());
        json!({"op": "reconcile", "proof": proof, "signature": STANDARD.encode(signature.to_bytes())})
    }
}

fn submit(child: &mut Child, input: &Value) {
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.to_string().as_bytes())
        .unwrap();
}

fn output(child: Child) -> Value {
    let output = child.wait_with_output().unwrap();
    assert!(output.stderr.is_empty());
    let value: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        output.status.code(),
        Some(if value["ok"] == true { 0 } else { 2 })
    );
    value
}

fn reservation(run_id: &str) -> Value {
    json!({
        "op": "reserve", "run_id": run_id, "scope": "prompt", "arm": "candidate",
        "step": "title", "visit": 1, "run_digest": "a".repeat(64), "request_digest": "b".repeat(64),
        "provider": "ollama-loopback", "model": "model:test", "endpoint": "http://127.0.0.1:9999/api/chat",
        "max_input_tokens": 5, "max_output_tokens": 4,
    })
}

fn completion(permit: &Value, input: i64, output: i64) -> Value {
    json!({
        "op": "complete", "intent": permit["intent"], "fence": permit["fence"],
        "input_tokens": input, "output_tokens": output,
    })
}

#[test]
fn independent_processes_cannot_overspend_shared_capacity() {
    let campaign = Campaign::new(16, 100, 32, 60);
    assert_eq!(
        campaign.run(reservation("missing"))["code"],
        "LEDGER_MISSING"
    );
    assert!(!campaign.database.exists());
    assert_eq!(campaign.run(json!({"op":"init"}))["state"], "initialized");
    assert_eq!(campaign.run(json!({"op":"init"}))["code"], "LEDGER_EXISTS");
    let results: Vec<_> = (0..12)
        .map(|i| campaign.start(reservation(&format!("run-{i}"))))
        .collect::<Vec<_>>()
        .into_iter()
        .map(output)
        .collect();
    let [permit] = results
        .iter()
        .filter(|result| result["ok"] == true)
        .collect::<Vec<_>>()[..]
    else {
        panic!("{results:?}");
    };
    assert_eq!(
        results
            .iter()
            .filter(|result| result["code"] == "BUDGET_EXHAUSTED")
            .count(),
        11
    );
    assert_eq!(campaign.run(completion(permit, 1, 2))["state"], "completed");
    assert_eq!(
        campaign.run(completion(permit, 1, 2))["code"],
        "STALE_FENCE"
    );
    let status = campaign.run(json!({"op":"status"}));
    assert_eq!(
        status["totals"],
        json!({
            "attempts":1, "reserved_tokens":0, "reserved_units":0, "pending_tokens":0, "pending_units":0,
            "consumed_tokens":3, "consumed_units":11, "released_tokens":6, "released_units":20
        })
    );
    assert!(status["attempts"][0].get("fence").is_none());
    assert_eq!(
        campaign.run(reservation("another"))["code"],
        "BUDGET_EXHAUSTED"
    );

    let yaml = fs::read_to_string(&campaign.config)
        .unwrap()
        .replace("max_units: 32", "max_units: 64");
    fs::write(&campaign.config, yaml).unwrap();
    assert_eq!(
        campaign.run(json!({"op":"status"}))["code"],
        "POLICY_MISMATCH"
    );
}

#[test]
fn expiry_holds_spend_and_reconciliation_cannot_be_replayed() {
    let campaign = Campaign::new(2, 9, 31, 1);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    let request = reservation("run");
    let permit = campaign.run(request.clone());
    assert_eq!(permit["ok"], true);
    let elapsed = || {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs()
    };
    while elapsed() < permit["expires_at"].as_u64().unwrap() {
        thread::sleep(Duration::from_millis(20));
    }
    assert_eq!(
        campaign.run(completion(&permit, 1, 1))["code"],
        "STALE_FENCE"
    );
    assert_eq!(campaign.run(request.clone())["code"], "DISPATCH_BLOCKED");
    assert_eq!(
        campaign.run(reservation("another"))["code"],
        "BUDGET_EXHAUSTED"
    );
    let status = campaign.run(json!({"op":"status","state":"uncertain"}));
    assert_eq!(status["attempts"][0]["intent"], permit["intent"]);
    assert_eq!(status["totals"]["pending_units"], 31);

    let absence = campaign.reconcile(&permit["intent"], "provider-record-1", "absent", 0, 0);
    let mut forged = absence.clone();
    forged["proof"]["evidence"] = json!("different");
    assert_eq!(campaign.run(forged)["code"], "INVALID_PROOF");
    assert_eq!(campaign.run(absence.clone())["state"], "absent");
    assert_eq!(campaign.run(absence)["code"], "EVIDENCE_REUSED");
    let mut changed = request.clone();
    changed["max_output_tokens"] = json!(3);
    assert_eq!(campaign.run(changed)["code"], "REQUEST_MISMATCH");
    let second = campaign.run(request.clone());
    assert_eq!(second["ok"], true);
    assert_ne!(permit["intent"], second["intent"]);
    let page = campaign.run(json!({"op":"status","limit":1}));
    assert_eq!(page["attempts"][0]["intent"], permit["intent"]);
    assert_eq!(
        campaign.run(json!({"op":"status","after":page["next"]}))["attempts"][0]["intent"],
        second["intent"]
    );
    while elapsed() < second["expires_at"].as_u64().unwrap() {
        thread::sleep(Duration::from_millis(20));
    }
    let reused = campaign.reconcile(&second["intent"], "provider-record-1", "completed", 2, 3);
    assert_eq!(campaign.run(reused)["code"], "EVIDENCE_REUSED");
    let completed = campaign.reconcile(&second["intent"], "provider-record-2", "completed", 2, 3);
    assert_eq!(campaign.run(completed)["state"], "completed");
    assert_eq!(campaign.run(request)["code"], "DISPATCH_BLOCKED");
    assert_eq!(
        campaign.run(reservation("another"))["code"],
        "BUDGET_EXHAUSTED"
    );
}

#[test]
fn rejects_untrusted_metadata_and_fences_inconsistent_usage() {
    let campaign = Campaign::new(2, 100, 100, 60);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    let mut request = reservation("run");
    request["content"] = json!("private-payload-sentinel");
    assert_eq!(
        campaign.run(request),
        json!({"ok":false,"code":"INVALID_REQUEST"})
    );
    let mut request = reservation("run");
    request["max_input_tokens"] = json!(9_007_199_254_740_992_i64);
    assert_eq!(campaign.run(request)["code"], "INVALID_REQUEST");
    let mut request = reservation("run");
    request["scope"] = json!("agent");
    let permit = campaign.run(request);
    assert_eq!(permit["ok"], true);
    assert_eq!(campaign.run(reservation("run"))["code"], "RUN_MISMATCH");
    assert_eq!(
        campaign.run(completion(&permit, 4, 5))["code"],
        "USAGE_MISMATCH"
    );
    assert_eq!(
        campaign.run(completion(&permit, 4, 4))["code"],
        "STALE_FENCE"
    );
    let status = campaign.run(json!({"op":"status","run_id":"run"}));
    assert_eq!(status["attempts"][0]["state"], "uncertain");
    assert!(
        !status
            .to_string()
            .contains(permit["fence"].as_str().unwrap())
    );
    let file = fs::read(&campaign.database).unwrap();
    assert!(
        !file
            .windows(64)
            .any(|part| part == permit["fence"].as_str().unwrap().as_bytes())
    );
}

#[test]
fn a_lost_acknowledgement_never_restores_or_reissues_the_permit() {
    let campaign = Campaign::new(20, 10_000, 10_000, 60);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    let request = reservation("lost-permit");
    let mut process = campaign.spawn();
    drop(process.stdout.take());
    submit(&mut process, &request);
    assert_eq!(process.wait().unwrap().code(), Some(2));
    let retries = (0..8)
        .map(|_| campaign.start(request.clone()))
        .collect::<Vec<_>>();
    for retry in retries {
        assert_eq!(output(retry)["code"], "DISPATCH_BLOCKED");
    }
    let status = campaign.run(json!({"op":"status","run_id":"lost-permit"}));
    assert_eq!(status["totals"]["attempts"], 1);
    assert_eq!(status["totals"]["reserved_units"], 31);
    assert!(status["attempts"][0].get("fence").is_none());
}

fn checkpoint(campaign: &Campaign) -> PathBuf {
    fs::read_dir(campaign.config.parent().unwrap())
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|file| {
            file.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| {
                    name.starts_with(".contextplay-dispatch-") && name.ends_with(".sqlite3")
                })
        })
        .expect("campaign checkpoint")
}

#[test]
fn rolling_back_either_file_rejects_a_duplicate_dispatch() {
    let campaign = Campaign::new(10, 1_000, 1_000, 60);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    let checkpoint = checkpoint(&campaign);
    let old_ledger = fs::read(&campaign.database).unwrap();
    let old_checkpoint = fs::read(&checkpoint).unwrap();
    let request = reservation("paid-run");
    let permit = campaign.run(request.clone());
    assert_eq!(permit["ok"], true);
    assert_eq!(
        campaign.run(completion(&permit, 1, 2))["state"],
        "completed"
    );

    let current_ledger = fs::read(&campaign.database).unwrap();
    fs::write(&campaign.database, old_ledger).unwrap();
    assert_eq!(campaign.run(request.clone())["code"], "STORAGE_ERROR");
    fs::write(&campaign.database, current_ledger).unwrap();

    let current_checkpoint = fs::read(&checkpoint).unwrap();
    fs::write(&checkpoint, old_checkpoint).unwrap();
    assert_eq!(campaign.run(request.clone())["code"], "STORAGE_ERROR");
    fs::write(&checkpoint, current_checkpoint).unwrap();
    assert_eq!(campaign.run(request)["code"], "DISPATCH_BLOCKED");
}

#[test]
fn a_missing_or_swapped_store_cannot_initialize_an_old_campaign() {
    let campaign = Campaign::new(10, 1_000, 1_000, 60);
    let other = Campaign::new(10, 1_000, 1_000, 60);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    assert_eq!(other.run(json!({"op":"init"}))["ok"], true);
    let witness = checkpoint(&campaign);
    let intact_checkpoint = fs::read(&witness).unwrap();
    fs::copy(checkpoint(&other), &witness).unwrap();
    assert_eq!(
        campaign.run(json!({"op":"status"}))["code"],
        "STORAGE_ERROR"
    );
    fs::remove_file(&witness).unwrap();
    assert_eq!(
        campaign.run(json!({"op":"status"}))["code"],
        "LEDGER_MISSING"
    );
    assert_eq!(campaign.run(json!({"op":"init"}))["code"], "LEDGER_EXISTS");
    assert!(!witness.exists());

    fs::write(&witness, intact_checkpoint).unwrap();
    fs::set_permissions(&witness, fs::Permissions::from_mode(0o600)).unwrap();
    fs::remove_file(&campaign.database).unwrap();
    assert_eq!(
        campaign.run(reservation("missing"))["code"],
        "LEDGER_MISSING"
    );
    assert_eq!(campaign.run(json!({"op":"init"}))["code"], "LEDGER_EXISTS");
    assert!(!campaign.database.exists());

    let yaml = fs::read_to_string(&campaign.config)
        .unwrap()
        .replace("dispatch.sqlite3", "renamed.sqlite3");
    fs::write(&campaign.config, yaml).unwrap();
    assert_eq!(campaign.run(json!({"op":"init"}))["code"], "LEDGER_EXISTS");
    assert!(!campaign.database.with_file_name("renamed.sqlite3").exists());
}

#[test]
fn wal_mode_is_refused_for_either_file() {
    let campaign = Campaign::new(10, 1_000, 1_000, 60);
    assert_eq!(campaign.run(json!({"op":"init"}))["ok"], true);
    for path in [&campaign.database, &checkpoint(&campaign)] {
        let connection = rusqlite::Connection::open(path).unwrap();
        assert_eq!(
            connection
                .query_row("PRAGMA journal_mode = WAL", [], |row| row
                    .get::<_, String>(0))
                .unwrap(),
            "wal"
        );
        drop(connection);
        assert_eq!(
            campaign.run(reservation("blocked"))["code"],
            "STORAGE_ERROR"
        );
        let connection = rusqlite::Connection::open(path).unwrap();
        assert_eq!(
            connection
                .query_row("PRAGMA journal_mode = DELETE", [], |row| row
                    .get::<_, String>(0))
                .unwrap(),
            "delete"
        );
    }
    assert_eq!(campaign.run(reservation("ready"))["ok"], true);
}

#[test]
fn storage_selection_is_explicit_and_never_falls_back() {
    let campaign = Campaign::new(10, 1_000, 1_000, 60);
    let policy = fs::read_to_string(&campaign.config).unwrap();
    let socket = campaign.config.parent().unwrap().display();
    let public = tempfile::tempdir().unwrap();
    fs::set_permissions(public.path(), fs::Permissions::from_mode(0o755)).unwrap();
    let pg = format!(
        "postgres: {{socket_dir: '{socket}', port: 5432, dbname: project, user: worker, authority_id: 550e8400-e29b-41d4-a716-446655440000}}"
    );
    let database = "database: dispatch.sqlite3";
    for invalid in [
        String::new(),
        format!("{database}\n{pg}"),
        format!("{database}\npostgres: null"),
        format!("database: null\n{pg}"),
        pg.replace("port: 5432", "port: 0"),
        pg.replace("user: worker", "user: worker, password: forbidden"),
        pg.replace("550e8400", "550E8400"),
        pg.replace(
            "dbname: project",
            "dbname: project, witness_dir: ./relative",
        ),
        pg.replace(
            &format!("'{socket}'"),
            &format!("'{}'", public.path().display()),
        ),
    ] {
        fs::write(&campaign.config, policy.replace(database, &invalid)).unwrap();
        assert_eq!(campaign.run(json!({"op":"init"}))["code"], "INVALID_CONFIG");
    }
    fs::write(&campaign.config, policy.replace(database, &pg)).unwrap();
    assert_eq!(campaign.run(json!({"op":"init"}))["code"], "STORAGE_ERROR");
    assert!(!campaign.database.exists());
    assert_eq!(
        fs::read_dir(campaign.config.parent().unwrap())
            .unwrap()
            .count(),
        1
    );
}
