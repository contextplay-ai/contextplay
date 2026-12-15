//! Chapter 33 private plans for the built-in offline Slides binding.
use super::*;
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::{io::Read, path::Path};

type Resolution = (Value, Value, u64, Option<String>);

const TABLE: &str = "
    CREATE TABLE IF NOT EXISTS studio_kit_plans(
        project TEXT NOT NULL, id TEXT NOT NULL, principal TEXT NOT NULL,
        digest TEXT NOT NULL, expires_at INTEGER NOT NULL, body TEXT NOT NULL,
        legacy_digest TEXT NOT NULL, PRIMARY KEY(project,id)
    );
    CREATE INDEX IF NOT EXISTS studio_kit_plans_expiry
        ON studio_kit_plans(project,expires_at);";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    base: String,
    edit: Patch,
    compare: bool,
    max_calls: u64,
    effect_policy: String,
    scope: String,
    input: Source,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Patch {
    binding: String,
    slot: String,
    operation: String,
    expected_digest: String,
    value: String,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Source {
    Snapshot(Snapshot),
    Typed(Typed),
    Workflow(Workflow),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    snapshot_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Typed {
    typed_input_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Workflow {
    entry_id: String,
    build_digest: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Submit {
    plan_id: String,
    digest: String,
}

fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._/-".contains(&b))
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn invalid() -> Error {
    Error::new(
        "INVALID_INPUT",
        "Supply a valid kit plan for the Slides title binding",
    )
}

fn stale_plan() -> Error {
    Error::new(
        "STALE_PLAN",
        "Review a fresh kit plan for the current release, inputs and policy",
    )
}

fn input_id(kind: &str, inputs: &impl Serialize) -> String {
    format!("{kind}-{}", digest(inputs))
}

impl Service {
    /// Discover the current immutable Slides base, slot and host-selected input references.
    pub fn kit_inputs(&self) -> Result<Value> {
        let current = self.channel()?;
        let title = &current["bundle"]["title"]["instruction"];
        let entry = &self.config.entry;
        Ok(json!({
            "base": current["revision"],
            "expected_digest": digest(title),
            "typed_input_id": input_id("title-input", &entry.inputs()),
            "entry_id": input_id("slides-entry", entry),
            "build_digest": self.config.kit_build_digest().ok(),
        }))
    }

    /// Store one expiring, principal-bound plan without executing any provider call.
    pub fn kit_preview(&self, principal: &str, body: &Value) -> Result<Value> {
        let (_, plan, ttl, _) = self.kit_translate(body)?;
        let mut db = self.db()?;
        db.execute_batch(TABLE)?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let current = channel(&tx, self.project())?;
        if current["revision"] != plan["revision"]
            || current["generation"] != plan["baseline_generation"]
        {
            return Err(stale_plan());
        }
        let timestamp = now();
        tx.execute(
            "DELETE FROM studio_kit_plans WHERE project=? AND expires_at<=?",
            params![self.project(), timestamp as i64],
        )?;
        let count: i64 = tx.query_row(
            "SELECT count(*) FROM studio_kit_plans WHERE project=?",
            [self.project()],
            |row| row.get(0),
        )?;
        if count >= self.config.platform.kit_max_plans as i64 {
            return Err(Error::new(
                "PLAN_CAPACITY",
                "Too many outstanding kit plans",
            ));
        }
        let expires = timestamp + ttl;
        let expires_wire: String = tx.query_row(
            "SELECT strftime('%Y-%m-%dT%H:%M:%SZ',?,'unixepoch')",
            [expires as i64],
            |row| row.get(0),
        )?;
        let id = Uuid::new_v4().to_string();
        let plan_digest = digest(&json!({
            "format":"contextplay-kit-plan-v1",
            "id":id, "project":self.project(), "principal":principal,
            "expires_at":expires, "body":body, "policy":self.kit_policy(), "legacy":plan["plan_digest"]
        }));
        tx.execute(
            "INSERT INTO studio_kit_plans(project,id,principal,digest,expires_at,body,legacy_digest)
             VALUES(?,?,?,?,?,?,?)",
            params![self.project(), id, principal, plan_digest, expires as i64, body.to_string(),
                plan["plan_digest"].as_str()],
        )?;
        tx.commit()?;
        self.require_plan_until_commit(expires);
        Ok(json!({
            "id":id, "digest":plan_digest, "expires_at":expires_wire,
            "max_calls":plan["max_attempts"]
        }))
    }

    /// Resolve the private plan and revalidate its entire legacy execution envelope.
    pub fn kit_resolve(&self, principal: &str, submit: &Value) -> Result<Resolution> {
        let submit: Submit = parse(submit.clone())?;
        if !valid_id(&submit.plan_id) || !valid_digest(&submit.digest) {
            return Err(invalid());
        }
        let (stored_digest, expires, body, legacy): (String, i64, String, String) = {
            let db = self.db()?;
            db.execute_batch(TABLE)?;
            db.query_row(
                "SELECT digest,expires_at,body,legacy_digest FROM studio_kit_plans
                 WHERE project=? AND id=? AND principal=?",
                params![self.project(), submit.plan_id, principal],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()?
            .ok_or_else(|| Error::new("NOT_FOUND", "Kit plan not found"))?
        };
        let expires = u64::try_from(expires).map_err(|_| stale_plan())?;
        if stored_digest != submit.digest || expires <= now() {
            return Err(stale_plan());
        }
        let body = decoded(&body)?;
        let (translated, plan, _, build) = self.kit_translate(&body).map_err(|error| {
            if error.code == "STORAGE_ERROR" {
                error
            } else {
                stale_plan()
            }
        })?;
        let current_digest = digest(&json!({
            "format":"contextplay-kit-plan-v1",
            "id":submit.plan_id, "project":self.project(), "principal":principal,
            "expires_at":expires, "body":body, "policy":self.kit_policy(), "legacy":plan["plan_digest"]
        }));
        if plan["plan_digest"] != legacy || current_digest != stored_digest || expires <= now() {
            return Err(stale_plan());
        }
        self.require_plan_until_commit(expires);
        Ok((translated, plan, expires, build))
    }

    fn kit_translate(&self, body: &Value) -> Result<Resolution> {
        let request: Request = parse(body.clone())?;
        let edit = request.edit;
        if !valid_digest(&request.base)
            || !valid_digest(&edit.expected_digest)
            || edit.binding != PATH
            || edit.slot != "instruction"
            || edit.operation != "replace"
            || !(1..=1_000_000_000).contains(&request.max_calls)
        {
            return Err(invalid());
        }
        bounded(&edit.value, 65_536)?;
        let current = self.channel()?;
        if current["revision"] != request.base {
            return Err(stale_plan());
        }
        if digest(&current["bundle"]["title"]["instruction"]) != edit.expected_digest {
            return Err(Error::new(
                "STALE_SLOT",
                "The production title instruction has changed",
            ));
        }
        let mut input = json!({
            "scope":request.scope, "target":TARGET, "compare":request.compare,
            "instruction":edit.value, "expected_slot_hash":edit.expected_digest
        });
        let entry = &self.config.entry;
        let mut build = None;
        match (
            request.scope.as_str(),
            request.effect_policy.as_str(),
            request.input,
        ) {
            ("prompt", "inert", Source::Snapshot(source)) if valid_id(&source.snapshot_id) => {
                let snapshot = self.get("invocations", &source.snapshot_id)?;
                if snapshot["release"] != request.base {
                    return Err(stale_plan());
                }
                input["invocation_id"] = json!(source.snapshot_id);
            }
            ("prompt", "inert", Source::Typed(source))
                if source.typed_input_id == input_id("title-input", &entry.inputs()) =>
            {
                input["inputs"] = entry.inputs();
            }
            ("workflow", "inert" | "fixtures", Source::Workflow(source))
                if source.entry_id == input_id("slides-entry", entry)
                    && valid_digest(&source.build_digest) =>
            {
                self.config.kit_check_build(&source.build_digest)?;
                build = Some(source.build_digest);
                input["entry"] = json!(entry);
            }
            _ => return Err(invalid()),
        }
        let plan = self.plan(input.clone())?;
        if plan["revision"] != request.base || plan["baseline_generation"] != current["generation"]
        {
            return Err(stale_plan());
        }
        let attempts = plan["max_attempts"].as_u64().ok_or_else(stale_plan)?;
        if attempts > request.max_calls || attempts == 0 {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "The plan exceeds the allowed call budget",
            ));
        }
        input["expected_plan_digest"] = plan["plan_digest"].clone();
        Ok((input, plan, self.config.platform.plan_ttl_seconds, build))
    }

    fn kit_policy(&self) -> String {
        digest(&json!({
            "format":"contextplay-kit-policy-v1",
            "plan_ttl_seconds":self.config.platform.plan_ttl_seconds,
            "kit_max_plans":self.config.platform.kit_max_plans,
            "prompts":self.config.available_prompts,
            "max_inferences":self.config.worker.max_inferences,
            "max_attempts":self.config.worker.slides_max_attempts,
        }))
    }

    /// Check the rollback target and promotion evidence against the selected generation.
    pub fn kit_rollback_evidence(
        &self,
        generation: u64,
        manifest: &str,
        evidence: &str,
    ) -> Result<()> {
        let db = self.db()?;
        let current = channel(&db, self.project())?;
        stale(&current, generation, None)?;
        let audit = object(&db, self.project(), "audit", &generation.to_string())?;
        if audit["action"] != "promote"
            || audit["generation"] != generation
            || audit["revision"] != current["revision"]
            || audit["previous"] != manifest
            || audit["evidence_id"] != evidence
            || !valid_digest(manifest)
            || !valid_id(evidence)
        {
            return Err(Error::new(
                "ROLLBACK_UNAVAILABLE",
                "Choose the prior release and its promotion evidence",
            ));
        }
        Ok(())
    }
}

impl Config {
    /// Verify that a workflow still uses the operator-selected offline build.
    pub fn kit_check_build(&self, expected: &str) -> Result<()> {
        if self.kit_build_digest()? != expected {
            return Err(stale_plan());
        }
        Ok(())
    }
}

impl Config {
    fn kit_build_digest(&self) -> Result<String> {
        let worker = &self.worker;
        if let Some(trust) = crate::worker_auth::admitted(worker)? {
            return Ok(digest(
                &json!({"format":"contextplay-kit-worker-v1","admission":trust.digest}),
            ));
        }
        crate::worker_auth::verify(worker)?;
        let root = worker.pythonpath.join("contextplay");
        if root.is_symlink() || !root.join("worker.py").is_file() {
            return Err(build_error());
        }
        let mut bytes_left = 128 * 1024 * 1024;
        let interpreter = file_digest(&worker.executable, &mut bytes_left)?;
        let mut files = BTreeMap::new();
        collect_sources(&root, &root, &mut files, &mut bytes_left, &mut 4096, 0)?;
        Ok(digest(&json!({
            "format":"contextplay-kit-worker-v1", "interpreter":interpreter, "files":files,
        })))
    }
}

fn build_error() -> Error {
    Error::new(
        "WORKER_UNTRUSTED",
        "Cannot fingerprint the configured Slides worker",
    )
}

fn file_digest(path: &Path, bytes_left: &mut u64) -> Result<String> {
    if !path.is_file() {
        return Err(build_error());
    }
    let file = fs::File::open(path).map_err(|_| build_error())?;
    let mut hash = Sha256::new();
    let size =
        std::io::copy(&mut file.take(*bytes_left + 1), &mut hash).map_err(|_| build_error())?;
    *bytes_left = bytes_left.checked_sub(size).ok_or_else(build_error)?;
    Ok(format!("{:x}", hash.finalize()))
}

fn collect_sources(
    root: &Path,
    directory: &Path,
    files: &mut BTreeMap<String, String>,
    bytes_left: &mut u64,
    entries_left: &mut usize,
    depth: usize,
) -> Result<()> {
    if depth > 16 {
        return Err(build_error());
    }
    for item in fs::read_dir(directory).map_err(|_| build_error())? {
        *entries_left = entries_left.checked_sub(1).ok_or_else(build_error)?;
        let item = item.map_err(|_| build_error())?;
        let path = item.path();
        if item.file_name() == "__pycache__" {
            continue;
        }
        let kind = item.file_type().map_err(|_| build_error())?;
        if kind.is_dir() {
            collect_sources(root, &path, files, bytes_left, entries_left, depth + 1)?;
        } else if kind.is_file() {
            let name = path
                .strip_prefix(root)
                .ok()
                .and_then(Path::to_str)
                .ok_or_else(build_error)?;
            files.insert(name.to_owned(), file_digest(&path, bytes_left)?);
        } else {
            return Err(build_error());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn studio() -> (tempfile::TempDir, Service) {
        let temp = tempfile::tempdir().unwrap();
        let mut config = Config::load(Path::new("config.yaml")).unwrap();
        config.database = temp.path().join("studio.db");
        config.worker.executable = temp.path().join("python");
        config.worker.pythonpath = temp.path().to_path_buf();
        fs::write(&config.worker.executable, "fixture interpreter").unwrap();
        fs::create_dir(temp.path().join("contextplay")).unwrap();
        fs::write(temp.path().join("contextplay/worker.py"), "fixture worker").unwrap();
        config.platform.kit_max_plans = 2;
        (temp, Service::open(config).unwrap())
    }

    fn prompt(ids: &Value) -> Value {
        json!({
            "base":ids["base"], "edit":{"binding":"slides/title","slot":"instruction",
                "operation":"replace","expected_digest":ids["expected_digest"],"value":SHORT},
            "compare":false,"max_calls":1,"effect_policy":"inert","scope":"prompt",
            "input":{"typed_input_id":ids["typed_input_id"]}
        })
    }

    fn submit(preview: &Value) -> Value {
        json!({"plan_id":preview["id"],"digest":preview["digest"]})
    }

    #[test]
    fn typed_and_captured_previews_are_distinct_and_actor_private() {
        let (temp, service) = studio();
        fs::remove_file(temp.path().join("contextplay/worker.py")).unwrap();
        let ids = service.kit_inputs().unwrap();
        assert!(ids["build_digest"].is_null());
        let typed = prompt(&ids);
        let first = service.kit_preview("alice", &typed).unwrap();
        assert_eq!(first["max_calls"], 1);
        assert!(first["expires_at"].as_str().unwrap().ends_with('Z'));
        let preview_deadline = service.governance_deadline();
        assert!(
            preview_deadline > now()
                && preview_deadline <= now() + service.config.platform.plan_ttl_seconds
        );
        let (input, plan, expiry, build) = service.kit_resolve("alice", &submit(&first)).unwrap();
        assert_eq!(input["expected_plan_digest"], plan["plan_digest"]);
        assert!(expiry > now());
        assert_eq!(preview_deadline, expiry);
        assert!(build.is_none());
        assert!(plan["invocation_id"].is_null());
        assert_eq!(
            service
                .kit_resolve("bob", &submit(&first))
                .unwrap_err()
                .code,
            "NOT_FOUND"
        );
        assert!(
            service
                .collection("kit_plans")
                .unwrap()
                .as_array()
                .unwrap()
                .is_empty()
        );

        let mut captured = typed;
        captured["input"] = json!({"snapshot_id":"demo-title"});
        let second = service.kit_preview("alice", &captured).unwrap();
        let (_, plan, _, _) = service.kit_resolve("alice", &submit(&second)).unwrap();
        assert_eq!(plan["invocation_id"], "demo-title");
        assert_eq!(
            service.kit_preview("alice", &captured).unwrap_err().code,
            "PLAN_CAPACITY"
        );
        service
            .db()
            .unwrap()
            .execute(
                "UPDATE studio_kit_plans SET expires_at=0 WHERE id=?",
                [first["id"].as_str().unwrap()],
            )
            .unwrap();
        assert_eq!(
            service
                .kit_resolve("alice", &submit(&first))
                .unwrap_err()
                .code,
            "STALE_PLAN"
        );
        assert!(service.kit_preview("alice", &captured).is_ok());
    }

    #[test]
    fn workflow_revalidates_worker_and_call_ceiling() {
        let (temp, service) = studio();
        let ids = service.kit_inputs().unwrap();
        let mut body = prompt(&ids);
        body["scope"] = json!("workflow");
        body["effect_policy"] = json!("fixtures");
        body["compare"] = json!(true);
        body["input"] = json!({"entry_id":ids["entry_id"],"build_digest":ids["build_digest"]});
        assert_eq!(
            service.kit_preview("alice", &body).unwrap_err().code,
            "BUDGET_EXCEEDED"
        );
        body["max_calls"] = json!(128);
        let preview = service.kit_preview("alice", &body).unwrap();
        let (input, plan, _, build) = service.kit_resolve("alice", &submit(&preview)).unwrap();
        assert_eq!(plan["scope"], "workflow");
        assert_eq!(plan["compare"], true);
        assert_eq!(preview["max_calls"], plan["max_attempts"]);
        assert_eq!(build.as_deref(), ids["build_digest"].as_str());
        fs::write(
            temp.path().join("contextplay/worker.py"),
            "different worker",
        )
        .unwrap();
        assert_eq!(
            service
                .kit_resolve("alice", &submit(&preview))
                .unwrap_err()
                .code,
            "STALE_PLAN"
        );
        // The resolved input alone must not authorize a later launch.
        assert_eq!(
            service
                .with_kit_worker(build)
                .experiment(input)
                .unwrap_err()
                .code,
            "STALE_PLAN"
        );
    }

    #[test]
    fn expired_resolved_input_cannot_start_an_arm() {
        let (_temp, service) = studio();
        let request = prompt(&service.kit_inputs().unwrap());
        let preview = service.kit_preview("author", &request).unwrap();
        let (input, _, _, _) = service.kit_resolve("author", &submit(&preview)).unwrap();
        service.require_plan_until_commit(now());
        assert_eq!(service.experiment(input).unwrap_err().code, "STALE_PLAN");
        assert_eq!(service.collection("experiments").unwrap(), json!([]));
    }

    #[test]
    fn rejects_unknown_fields_and_same_revision_at_a_new_generation() {
        let (_temp, service) = studio();
        let mut body = prompt(&service.kit_inputs().unwrap());
        body["input"]["snapshot_id"] = json!("demo-title");
        assert_eq!(
            service.kit_preview("alice", &body).unwrap_err().code,
            "INVALID_INPUT"
        );
        let mut captured = body.clone();
        captured["input"] = json!({"snapshot_id":"demo-title"});
        service.db().unwrap().execute(
            "UPDATE studio_objects SET body=json_remove(body,'$.release') WHERE kind='invocations'",
            [],
        ).unwrap();
        assert_eq!(
            service.kit_preview("alice", &captured).unwrap_err().code,
            "STALE_PLAN"
        );
        body["input"].as_object_mut().unwrap().remove("snapshot_id");
        let preview = service.kit_preview("alice", &body).unwrap();
        service
            .db()
            .unwrap()
            .execute("UPDATE studio_channels SET generation=generation+1", [])
            .unwrap();
        assert_eq!(
            service
                .kit_resolve("alice", &submit(&preview))
                .unwrap_err()
                .code,
            "STALE_PLAN"
        );
    }

    #[test]
    fn rollback_requires_the_current_promotions_evidence_and_previous_revision() {
        let (_temp, service) = studio();
        let current = service.channel().unwrap();
        let previous = "a".repeat(64);
        {
            let db = service.db().unwrap();
            db.execute("UPDATE studio_channels SET generation=2", [])
                .unwrap();
            put(
                &db,
                service.project(),
                "audit",
                "2",
                &json!({
                    "generation":2, "action":"promote", "revision":current["revision"],
                    "previous":previous, "evidence_id":"evaluation-1"
                }),
            )
            .unwrap();
        }
        service
            .kit_rollback_evidence(2, &previous, "evaluation-1")
            .unwrap();
        assert_eq!(
            service
                .kit_rollback_evidence(2, &previous, "different-evaluation")
                .unwrap_err()
                .code,
            "ROLLBACK_UNAVAILABLE"
        );
        assert_eq!(
            service
                .kit_rollback_evidence(1, &previous, "evaluation-1")
                .unwrap_err()
                .code,
            "STALE_GENERATION"
        );
    }
}
