//! SQLite-backed local studio registry. Channel changes and audit entries commit together.
mod kit;

use crate::{
    Error, Result,
    core::*,
    replay::{Input, Prepared},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    sync::atomic::{AtomicU64, Ordering},
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use uuid::Uuid;

/// A host-provided snapshot of authorized humans for one workflow and tenant.
/// Never deserialize these assignments from an HTTP request.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct GovernanceRoster {
    pub duties: BTreeMap<String, BTreeSet<String>>,
    pub owners: BTreeMap<String, BTreeSet<String>>,
    pub followup_seconds: u64,
    pub exception_seconds: u64,
    pub epoch: u64,
    pub policy_sha256: String,
    pub catalog: Arc<BTreeMap<String, String>>,
}

#[derive(Clone)]
pub struct Service {
    pub(crate) governance: Option<Arc<GovernanceRoster>>,
    governance_deadline: Arc<AtomicU64>,
    kit_worker: Option<String>,
    pub(crate) config: Arc<Config>,
    pub(crate) db: Arc<Mutex<Connection>>,
    pub(crate) work: Arc<tokio::sync::Semaphore>,
    pub(crate) team_reviewers: Option<(Arc<BTreeSet<String>>, bool)>,
    pub(crate) team_review_epoch: Option<String>,
    pub(crate) study_journal: Option<Arc<dyn crate::StudyJournal>>,
}

impl Service {
    /// Initialize the project, optionally recording the tutorial fixture on first open.
    pub fn open(mut config: Config) -> Result<Self> {
        if let Some(policy) = &mut config.worker.admission {
            // A team operation uses its own Service and shares it only with its task clones.
            policy.used = Default::default();
        }
        config.validate()?;
        if let Some(parent) = config
            .database
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
        {
            fs::create_dir_all(parent).map_err(|e| Error::new("STORAGE_ERROR", e.to_string()))?;
        }
        let mut db = Connection::open(&config.database)?;
        db.busy_timeout(Duration::from_secs(5))?;
        db.execute_batch(
            "PRAGMA journal_mode = WAL;
             CREATE TABLE IF NOT EXISTS studio_objects(
               project TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
               PRIMARY KEY(project,kind,id));
             CREATE TABLE IF NOT EXISTS studio_channels(
               project TEXT PRIMARY KEY, generation INTEGER NOT NULL, revision TEXT NOT NULL);",
        )?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let revision = digest(&config.baseline);
        let project = &config.project;
        put(&tx, project, "bundles", &revision, &json!(config.baseline))?;
        put(
            &tx,
            project,
            "versions",
            &revision,
            &json!({"id":revision,"revision":revision,"bundle":config.baseline}),
        )?;
        if tx.execute(
            "INSERT OR IGNORE INTO studio_channels VALUES (?1,1,?2)",
            params![project, revision],
        )? == 1
        {
            put(
                &tx,
                project,
                "audit",
                "1",
                &json!({"generation":1,"action":"initial","previous":null,"revision":revision,"created_at":now()}),
            )?;
            if config.seed_demo_invocation {
                let inputs = config.entry.inputs();
                let request = render(&config.baseline, "title", &inputs)?;
                let response = infer("title", &request)?;
                let mut reads = vec![json!({"source":"outline.topic","value":inputs["topic"]})];
                if config.baseline.title.include_audience {
                    reads.push(json!({"source":"entry.audience","value":inputs["audience"]}));
                }
                put(
                    &tx,
                    project,
                    "invocations",
                    "demo-title",
                    &json!({
                        "id":"demo-title","format":1,"run_id":"demo-slides","path":PATH,"step":"title",
                        "turn":1,"visit":1,"attempt":1,"status":"complete","parents":[],"entry":config.entry,
                        "inputs":inputs,"request":request,"response":response,"release":revision,"pin":revision,
                        "request_hash":digest(&request),"slots":slots(&request),"fidelity":"exact",
                        "boundary":"local_provider","fixture_policy":"synthetic-v1",
                        "reads":reads,
                    }),
                )?;
            }
        }
        for dataset in &config.datasets {
            if dataset.split == "development" {
                put(&tx, project, "datasets", &dataset.id, &json!(dataset))?;
                put(
                    &tx,
                    project,
                    "dataset_versions",
                    &format!("{}@{}", dataset.id, dataset.version),
                    &json!(dataset),
                )?;
            }
        }
        tx.commit()?;
        let work = Arc::new(tokio::sync::Semaphore::new(config.worker.max_parallel));
        Ok(Self {
            config: Arc::new(config),
            db: Arc::new(Mutex::new(db)),
            work,
            team_reviewers: None,
            team_review_epoch: None,
            governance: None,
            governance_deadline: Arc::new(AtomicU64::new(u64::MAX)),
            kit_worker: None,
            study_journal: None,
        })
    }

    /// Limit release decisions to live federated reviewers in this tenant.
    pub fn with_reviewers(self, reviewers: BTreeSet<String>) -> Self {
        self.with_team_reviewers(reviewers, true)
    }

    /// Limit release decisions to eligible team reviewers using the current identity mode.
    pub fn with_team_reviewers(mut self, reviewers: BTreeSet<String>, federated: bool) -> Self {
        self.team_reviewers = Some((Arc::new(reviewers), federated));
        self
    }

    /// Bind issued and provisional team approvals to a persisted reviewer authority epoch.
    pub fn with_review_epoch(mut self, epoch: String) -> Self {
        self.team_review_epoch = Some(epoch);
        self
    }

    /// Attach the live release authority to one authenticated team operation.
    pub fn with_governance(mut self, roster: GovernanceRoster) -> Self {
        self.governance = Some(Arc::new(roster));
        self
    }

    pub(crate) fn require_current_until_commit(&self, deadline: u64) {
        if self.governance.is_some() {
            self.governance_deadline
                .fetch_min(deadline, Ordering::AcqRel);
        }
    }

    /// Attach only the workflow build resolved from a private team plan.
    pub fn with_kit_worker(mut self, expected: Option<String>) -> Self {
        self.kit_worker = expected;
        self
    }

    // Plan previews can expire independently of optional workflow governance.
    pub(crate) fn require_plan_until_commit(&self, deadline: u64) {
        self.governance_deadline
            .fetch_min(deadline, Ordering::AcqRel);
    }

    /// Earliest plan or release deadline for this team's publication transaction.
    pub fn governance_deadline(&self) -> u64 {
        self.governance_deadline.load(Ordering::Acquire)
    }

    /// Bind the queue host's private journal to this service instance only.
    pub fn with_study_journal(mut self, journal: Arc<dyn crate::StudyJournal>) -> Self {
        self.study_journal = Some(journal);
        self
    }

    pub(crate) fn db(&self) -> Result<MutexGuard<'_, Connection>> {
        self.db
            .lock()
            .map_err(|_| Error::new("STORAGE_ERROR", "Unable to open the local registry lock"))
    }

    fn project(&self) -> &str {
        &self.config.project
    }

    /// Resolve the studio production generation, immutable revision digest, and bundle.
    pub fn channel(&self) -> Result<Value> {
        channel(&*self.db()?, self.project())
    }

    pub(crate) fn workspace(&self) -> Result<Value> {
        let db = self.db()?;
        let project = self.project();
        let mut datasets = list(&db, project, "datasets", 100)?;
        datasets.extend(
            self.config
                .datasets
                .iter()
                .filter(|d| d.split == "holdout")
                .map(|d| json!(d)),
        );
        Ok(json!({
            "project":project,"channel":channel(&db,project)?,"entry":self.config.entry,
            "invocation":lookup(&db,project,"invocations","demo-title")?,
            "invocations":list(&db,project,"invocations",50)?,
            "drafts":list(&db,project,"drafts",50)?,"versions":list(&db,project,"versions",50)?,
            "datasets":datasets,"experiments":list(&db,project,"experiments",20)?,
            "evaluations":list(&db,project,"evaluations",50)?,"audit":list(&db,project,"audit",50)?,"target":TARGET,"profile":MODEL,
            "available_prompts":self.config.available_prompts,"layout_limit":self.config.layout_limit,
            "default_draft":{"instruction":self.config.draft_prompt},
        }))
    }

    pub(crate) fn get(&self, kind: &str, id: &str) -> Result<Value> {
        object(&*self.db()?, self.project(), kind, id)
    }

    pub(crate) fn collection(&self, kind: &str) -> Result<Value> {
        if kind == "datasets" {
            return Ok(self.workspace()?["datasets"].clone());
        }
        Ok(json!(list(&*self.db()?, self.project(), kind, 100)?))
    }

    pub(crate) fn run_calls(&self, run: &str) -> Result<Value> {
        let db = self.db()?;
        let mut query = db.prepare(
            "SELECT body FROM studio_objects WHERE project=?1 AND kind='invocations'
             AND json_extract(body,'$.run_id')=?2 ORDER BY json_extract(body,'$.turn'),json_extract(body,'$.attempt')"
        )?;
        let rows = query
            .query_map(params![self.project(), run], |row| row.get::<_, String>(0))?
            .map(|row| decoded(&row?))
            .collect::<Result<Vec<_>>>()?;
        Ok(json!(rows))
    }

    fn bundle_for(&self, db: &Connection, revision: &str) -> Result<Bundle> {
        parse(object(db, self.project(), "bundles", revision)?)
    }

    fn resolve_candidate(&self, db: &Connection, baseline: &Bundle, edit: Edit) -> Result<Bundle> {
        edit.validate()?;
        let bundle = match (edit.draft_id, edit.revision) {
            (Some(id), None) => {
                parse(object(db, self.project(), "drafts", &id)?["bundle"].clone())?
            }
            (None, Some(id)) => self.bundle_for(db, &id)?,
            (None, None) => {
                let instruction = if edit.instruction.is_none() && edit.include_audience.is_none() {
                    Some(self.config.draft_prompt.clone())
                } else {
                    edit.instruction
                };
                baseline.patched(instruction, edit.include_audience)
            }
            _ => unreachable!("validated edit"),
        };
        bundle.validate(&self.config)?;
        Ok(bundle)
    }

    fn prepare(&self, value: Value) -> Result<Prepared> {
        let mut input: Input = parse(value)?;
        let db = self.db()?;
        let project = self.project();
        let current = channel(&db, project)?;
        if input.scope == "workflow" && input.entry.is_none() {
            input.entry = Some(self.config.entry.clone());
        }
        let snapshot = if input.scope == "workflow" || input.inputs.is_some() {
            Value::Null
        } else if let Some(id) = input.invocation_id.as_deref() {
            object(&db, project, "invocations", id)?
        } else {
            lookup(&db, project, "invocations", "demo-title")?.ok_or_else(|| {
                Error::new(
                    "FIXTURE_MISS",
                    "Supply explicit title inputs or select a saved invocation",
                )
            })?
        };
        if input.scope != "inspect" && !snapshot.is_null() && snapshot["fidelity"] != "exact" {
            return Err(Error::new(
                "INCOMPLETE_SNAPSHOT",
                "Capture the complete authorized request before replay",
            ));
        }
        let pin = snapshot["release"]
            .as_str()
            .or_else(|| current["revision"].as_str())
            .expect("channel");
        let baseline = if input.scope == "inspect" {
            parse(current["bundle"].clone())?
        } else if input.draft_id.is_some() && snapshot.is_null() {
            let draft = object(
                &db,
                project,
                "drafts",
                input.draft_id.as_deref().expect("draft"),
            )?;
            self.bundle_for(&db, draft["base_revision"].as_str().expect("draft pin"))?
        } else {
            self.bundle_for(&db, pin)?
        };
        let candidate = if input.scope == "inspect" {
            baseline.clone()
        } else {
            if let Some(id) = input.draft_id.as_ref() {
                let draft = object(&db, project, "drafts", id)?;
                if draft["base_revision"] != digest(&baseline) {
                    return Err(Error::new(
                        "RELEASE_MISMATCH",
                        "Choose an invocation recorded against the draft base",
                    ));
                }
            }
            self.resolve_candidate(
                &db,
                &baseline,
                Edit {
                    instruction: input.instruction.take(),
                    include_audience: input.include_audience.take(),
                    draft_id: input.draft_id.take(),
                    revision: input.revision.take(),
                    target: input.target.clone(),
                },
            )?
        };
        let expected_plan_digest = input.expected_plan_digest.take();
        let mut prepared = Prepared::new(&self.config, input, snapshot, baseline, candidate)?;
        prepared.plan["baseline_generation"] = current["generation"].clone();
        prepared.plan["input_digest"] = json!(digest(&json!({
            "inputs":prepared.inputs,"entry":prepared.entry,"snapshot":prepared.snapshot,
        })));
        if matches!(prepared.scope.as_str(), "workflow" | "node" | "branch")
            && let Some(trust) = crate::worker_auth::admitted(&self.config.worker)?
        {
            prepared.plan["worker_admission"] = json!(trust);
        }
        prepared.plan["policy"] = json!(self.current_policy());
        let plan_digest = digest(&prepared.plan);
        if expected_plan_digest
            .as_ref()
            .is_some_and(|expected| expected != &plan_digest)
        {
            return Err(Error::new(
                "STALE_PLAN",
                "Review a new replay plan for the current release and inputs",
            ));
        }
        prepared.plan["plan_digest"] = json!(plan_digest);
        Ok(prepared)
    }

    pub(crate) fn plan(&self, value: Value) -> Result<Value> {
        let prepared = self.prepare(value)?;
        Ok(prepared.plan)
    }

    pub(crate) fn experiment(&self, value: Value) -> Result<Value> {
        let prepared = self.prepare(value)?;
        let report = prepared.execute(
            &self.config,
            self.governance_deadline(),
            self.kit_worker.as_deref(),
        )?;
        let mut db = self.db()?;
        let project = self.project();
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let id = report["id"].as_str().expect("experiment id");
        for bundle in [&prepared.baseline, &prepared.candidate] {
            put(&tx, project, "bundles", &digest(bundle), &json!(bundle))?;
        }
        if prepared.scope != "inspect" {
            for arm in [&report["candidate"], &report["baseline"]] {
                if let Some(calls) = arm["calls"].as_array() {
                    for call in calls {
                        put(
                            &tx,
                            project,
                            "invocations",
                            call["id"].as_str().expect("invocation id"),
                            call,
                        )?;
                    }
                }
            }
        }
        put(&tx, project, "experiments", id, &report)?;
        tx.commit()?;
        Ok(report)
    }

    pub(crate) fn draft(&self, value: Value) -> Result<Value> {
        let edit: Edit = parse(value)?;
        let db = self.db()?;
        let project = self.project();
        let pin = channel(&db, project)?;
        let baseline: Bundle = parse(pin["bundle"].clone())?;
        let bundle = self.resolve_candidate(&db, &baseline, edit)?;
        let patch = changes(&json!(baseline), &json!(bundle));
        let id = Uuid::new_v4().to_string();
        let report = json!({
            "id":id,"target":TARGET,"revision":digest(&bundle),"base_revision":pin["revision"],
            "instruction":bundle.title.instruction,"include_audience":bundle.title.include_audience,
            "bundle":bundle,"changes":patch,"created_at":now(),
        });
        put(&db, project, "drafts", &id, &report)?;
        Ok(report)
    }

    pub(crate) fn version(&self, value: Value) -> Result<Value> {
        let edit: Edit = parse(value)?;
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let project = self.project();
        let pin = channel(&tx, project)?;
        let base = edit
            .draft_id
            .as_ref()
            .map(|id| object(&tx, project, "drafts", id))
            .transpose()?
            .map(|draft| draft["base_revision"].clone())
            .unwrap_or_else(|| pin["revision"].clone());
        let baseline = self.bundle_for(&tx, base.as_str().expect("base revision"))?;
        let draft_id = edit.draft_id.clone();
        let bundle = self.resolve_candidate(&tx, &baseline, edit)?;
        let revision = digest(&bundle);
        let report = json!({
            "id":revision,"revision":revision,"bundle":bundle,"base_revision":base,
            "draft_id":draft_id,"created_at":now(),
        });
        put(&tx, project, "bundles", &revision, &json!(bundle))?;
        put(&tx, project, "versions", &revision, &report)?;
        let version = object(&tx, project, "versions", &revision)?;
        tx.commit()?;
        Ok(version)
    }

    pub(crate) fn capture(&self, value: Value) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Batch {
            events: Vec<Event>,
        }
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Event {
            id: String,
            invocation: Value,
        }
        let batch: Batch = parse(value)?;
        if batch.events.is_empty() || batch.events.len() > 100 {
            return Err(Error::new(
                "INVALID_INPUT",
                "Send between one and 100 events per batch",
            ));
        }
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut ids = Vec::new();
        let mut accepted = 0;
        for event in batch.events {
            bounded(&event.id, 128)?;
            if event.id == "demo-title" {
                return Err(Error::new(
                    "EVENT_CONFLICT",
                    "The tutorial invocation ID is reserved",
                ));
            }
            let original = digest(&event.invocation);
            let mut invocation = event.invocation;
            let fields = [
                "run_id",
                "path",
                "step",
                "turn",
                "visit",
                "attempt",
                "status",
                "release",
                "request_hash",
                "fidelity",
                "inputs",
                "request",
                "response",
                "slots",
                "boundary",
                "fixture_policy",
                "parents",
                "reads",
                "format",
                "task",
            ];
            let Some(record) = invocation.as_object() else {
                return Err(Error::new("INVALID_INPUT", "Expected an invocation object"));
            };
            let is_digest = |value: &Value| {
                value
                    .as_str()
                    .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
            };
            let is_identifier =
                |value: &Value| value.as_str().is_some_and(|s| bounded(s, 128).is_ok());
            let is_exact = invocation["fidelity"] == "exact";
            let parents_valid = invocation["parents"].is_null()
                || invocation["parents"]
                    .as_array()
                    .is_some_and(|ids| ids.len() <= 16 && ids.iter().all(is_identifier));
            if record.keys().any(|k| !fields.contains(&k.as_str()))
                || !is_identifier(&invocation["run_id"])
                || !is_identifier(&invocation["path"])
                || !is_identifier(&invocation["step"])
                || invocation["path"]
                    .as_str()
                    .and_then(|path| path.rsplit('/').next())
                    != invocation["step"].as_str()
                || !matches!(invocation["fidelity"].as_str(), Some("metadata" | "exact"))
                || !matches!(
                    invocation["status"].as_str(),
                    Some("complete" | "error" | "incomplete" | "partial" | "cancelled")
                )
                || !invocation["boundary"].is_null() && invocation["boundary"] != "client_request"
                || !invocation["format"].is_null() && invocation["format"] != 1
                || !invocation["fixture_policy"].is_null()
                    && invocation["fixture_policy"] != "synthetic-v1"
                || !invocation["task"].is_null() && !is_identifier(&invocation["task"])
                || !parents_valid
                || !invocation["reads"].is_null()
                || !(invocation["release"].is_null()
                    || invocation["release"] == ""
                    || is_digest(&invocation["release"]))
                || !invocation["request_hash"].is_null() && !is_digest(&invocation["request_hash"])
                || invocation["turn"].as_u64().is_none_or(|i| i == 0)
                || !invocation["visit"].is_null()
                    && invocation["visit"].as_u64().is_none_or(|i| i == 0)
                || invocation["attempt"].as_u64().is_none_or(|i| i == 0)
            {
                return Err(Error::new(
                    "INVALID_INPUT",
                    "Capture requires a valid invocation identity and fidelity",
                ));
            }
            if is_exact
                && (!is_digest(&invocation["release"])
                    || !matches!(
                        (invocation["path"].as_str(), invocation["step"].as_str()),
                        (Some(PATH), Some("title")) | (Some("slides/outline"), Some("outline"))
                    ))
            {
                return Err(Error::new(
                    "INCOMPLETE_SNAPSHOT",
                    "Exact capture requires a pinned studio binding",
                ));
            }
            if invocation["fidelity"] == "exact" {
                if invocation["status"] != "complete"
                    || invocation["request_hash"] != digest(&invocation["request"])
                {
                    return Err(Error::new(
                        "INCOMPLETE_SNAPSHOT",
                        "Exact capture requires a complete request and matching digest",
                    ));
                }
                let step = invocation["step"].as_str().expect("validated step");
                let response = infer(step, &invocation["request"])?;
                if invocation["response"] != response {
                    return Err(Error::new(
                        "UNSAFE_REQUEST",
                        "Exact capture requires the registered synthetic provider response",
                    ));
                }
                // Approved fixture values are narrowly scoped to typed inputs and provider payloads.
                if !invocation["inputs"].is_null() {
                    let keys: &[&str] = if step == "title" {
                        &["topic", "audience"]
                    } else {
                        &["brief"]
                    };
                    if !invocation["inputs"].as_object().is_some_and(|v| {
                        v.keys().all(|k| keys.contains(&k.as_str()))
                            && v.values()
                                .all(|v| v.as_str().is_some_and(|s| bounded(s, 512).is_ok()))
                    }) {
                        return Err(Error::new(
                            "UNSAFE_REQUEST",
                            "Supply only the approved input fields",
                        ));
                    }
                }
                if !invocation["slots"].is_null()
                    && invocation["slots"]
                        != if step == "title" {
                            slots(&invocation["request"])
                        } else {
                            json!([])
                        }
                {
                    return Err(Error::new(
                        "INVALID_SLOT",
                        "Captured source map disagrees with the approved slot",
                    ));
                }
            } else if ["request", "inputs", "response", "slots", "reads"]
                .iter()
                .any(|key| !invocation[*key].is_null())
            {
                return Err(Error::new(
                    "INCOMPLETE_SNAPSHOT",
                    "Metadata capture must omit recoverable content",
                ));
            }
            if let Some(old) = lookup(&tx, self.project(), "events", &event.id)? {
                if old["hash"] != original {
                    return Err(Error::new(
                        "EVENT_CONFLICT",
                        "An event identifier already has different content",
                    ));
                }
            } else {
                invocation["id"] = json!(event.id);
                invocation["format"] = json!(1);
                put(
                    &tx,
                    self.project(),
                    "events",
                    &event.id,
                    &json!({"hash":original}),
                )?;
                if !put(&tx, self.project(), "invocations", &event.id, &invocation)? {
                    return Err(Error::new(
                        "EVENT_CONFLICT",
                        "An invocation identifier already exists",
                    ));
                }
                accepted += 1;
            }
            ids.push(event.id);
        }
        tx.commit()?;
        Ok(json!({"accepted":accepted,"duplicate":ids.len()-accepted,"ids":ids}))
    }

    pub(crate) fn case(&self, value: Value) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Input {
            invocation_id: String,
            dataset_id: String,
            label: Option<String>,
        }
        let input: Input = parse(value)?;
        if let Some(label) = input.label.as_ref() {
            bounded(label, 256)?;
        }
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let project = self.project();
        let snapshot = object(&tx, project, "invocations", &input.invocation_id)?;
        if snapshot["fidelity"] != "exact"
            || snapshot["step"] != "title"
            || snapshot["dispatch"] == "not_dispatched"
        {
            return Err(Error::new(
                "INCOMPLETE_SNAPSHOT",
                "Case creation requires an exact title fixture",
            ));
        }
        let entry = if snapshot["entry"].is_null() {
            let topic = snapshot["inputs"]["topic"]
                .as_str()
                .ok_or_else(|| Error::new("FIXTURE_MISS", "Capture title topic for this case"))?;
            let audience = snapshot["inputs"]["audience"].as_str().ok_or_else(|| {
                Error::new("FIXTURE_MISS", "Capture title audience for this case")
            })?;
            if topic.contains(':') {
                return Err(Error::new(
                    "FIXTURE_MISS",
                    "Capture the original workflow entry for this title topic",
                ));
            }
            Entry {
                brief: topic.to_owned(),
                audience: audience.to_owned(),
                skip_title: false,
                title_visits: 1,
            }
        } else {
            parse(snapshot["entry"].clone())?
        };
        entry.validate()?;
        let mut dataset = self.dataset(&tx, Some(&input.dataset_id), "development")?;
        if dataset.split != "development" || dataset.id != input.dataset_id {
            return Err(Error::new(
                "POLICY_DENIED",
                "Saved cases may only be appended to a current development dataset",
            ));
        }
        let case = Case {
            id: Uuid::new_v4().to_string(),
            entry,
            label: input.label,
            invocation_id: Some(input.invocation_id),
        };
        dataset.version += 1;
        dataset.cases.push(case.clone());
        let body = json!(dataset);
        tx.execute(
            "UPDATE studio_objects SET body=?1 WHERE project=?2 AND kind='datasets' AND id=?3",
            params![body.to_string(), project, dataset.id],
        )?;
        put(
            &tx,
            project,
            "dataset_versions",
            &format!("{}@{}", dataset.id, dataset.version),
            &body,
        )?;
        tx.commit()?;
        Ok(
            json!({"id":case.id,"case":case,"dataset_id":dataset.id,"dataset_version":dataset.version,"dataset":dataset}),
        )
    }

    pub(crate) fn dataset_resource(&self, id: &str) -> Result<Value> {
        Ok(json!(self.dataset(
            &*self.db()?,
            Some(id),
            "development"
        )?))
    }

    fn dataset(&self, db: &Connection, id: Option<&str>, default_split: &str) -> Result<Dataset> {
        let configured = self.config.datasets.iter().find(|d| match id {
            Some(id) => d.id == id,
            None => d.split == default_split,
        });
        if let Some(ds) = configured {
            return if ds.split == "holdout" {
                Ok(ds.clone())
            } else {
                parse(object(db, self.project(), "datasets", &ds.id)?)
            };
        }
        if let Some(id) = id {
            if let Some(ds) = self
                .config
                .datasets
                .iter()
                .find(|d| d.split == "holdout" && id == format!("{}@{}", d.id, d.version))
            {
                return Ok(ds.clone());
            }
            return parse(object(db, self.project(), "dataset_versions", id)?);
        }
        Err(Error::new(
            "NOT_FOUND",
            "The requested dataset does not exist",
        ))
    }

    pub(crate) fn evaluate(&self, value: Value) -> Result<Value> {
        // List the edit fields here because serde cannot reject unknown keys beside a flattened struct.
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Input {
            dataset_id: Option<String>,
            #[serde(default)]
            compare: bool,
            instruction: Option<String>,
            include_audience: Option<bool>,
            draft_id: Option<String>,
            revision: Option<String>,
            target: Option<String>,
        }
        let input: Input = parse(value)?;
        let edit = Edit {
            instruction: input.instruction,
            include_audience: input.include_audience,
            draft_id: input.draft_id,
            revision: input.revision,
            target: input.target,
        };
        let (dataset, baseline, candidate, generation) = {
            let db = self.db()?;
            let dataset = self.dataset(&db, input.dataset_id.as_deref(), "holdout")?;
            let pin = channel(&db, self.project())?;
            let baseline = parse(pin["bundle"].clone())?;
            let candidate = self.resolve_candidate(&db, &baseline, edit)?;
            (
                dataset,
                baseline,
                candidate,
                pin["generation"].as_u64().expect("channel generation"),
            )
        };
        let cost = dataset
            .cases
            .iter()
            .map(|case| case.entry.inferences())
            .sum::<usize>()
            * if input.compare { 2 } else { 1 };
        self.check_budget(cost)?;
        let mut result = self.score(&dataset, &baseline, &candidate, input.compare)?;
        result["baseline_generation"] = json!(generation);
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let project = self.project();
        put(
            &tx,
            project,
            "bundles",
            &digest(&candidate),
            &json!(candidate),
        )?;
        put(
            &tx,
            project,
            "evaluations",
            result["id"].as_str().expect("evaluation id"),
            &result,
        )?;
        tx.commit()?;
        Ok(result)
    }

    fn score(
        &self,
        dataset: &Dataset,
        baseline: &Bundle,
        candidate: &Bundle,
        compare: bool,
    ) -> Result<Value> {
        let mut rows = Vec::new();
        let mut passed = 0;
        let mut baseline_passed = 0;
        for case in &dataset.cases {
            let input = Input {
                scope: "workflow".to_owned(),
                instruction: None,
                include_audience: None,
                invocation_id: None,
                inputs: None,
                entry: Some(case.entry.clone()),
                target: None,
                target_visit: None,
                draft_id: None,
                revision: None,
                expected_plan_digest: None,
                expected_slot_hash: None,
                compare,
            };
            let prepared = Prepared::new(
                &self.config,
                input,
                Value::Null,
                baseline.clone(),
                candidate.clone(),
            )?;
            let report = prepared.execute(
                &self.config,
                self.governance_deadline(),
                self.kit_worker.as_deref(),
            )?;
            let mut row = score_case(case, &report["candidate"]);
            passed += usize::from(row["passed"] == true);
            if compare {
                row["baseline"] = score_case(case, &report["baseline"]);
                baseline_passed += usize::from(row["baseline"]["passed"] == true);
            }
            rows.push(row);
        }
        let mut result = json!({
            "id":Uuid::new_v4(),"dataset_id":dataset.id,"dataset_version":dataset.version,"dataset_digest":digest(dataset),
            "split":dataset.split,"revision":digest(candidate),"baseline_revision":digest(baseline),"bundle":candidate,
            "cases":rows.len(),"passed":passed,"rows":rows,"scope":"workflow","model":MODEL,"grader":"title-rubric-v1",
            "policy":self.current_policy(),"created_at":now(),
        });
        if let Some(trust) = crate::worker_auth::admitted(&self.config.worker)? {
            result["worker_admission"] = json!(trust);
        }
        if compare {
            result["baseline_passed"] = json!(baseline_passed);
            result["delta_passed"] = json!(passed as i64 - baseline_passed as i64);
        }
        Ok(result)
    }

    fn check_budget(&self, calls: usize) -> Result<()> {
        if calls > self.config.worker.max_inferences {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "The requested study exceeds the configured inference limit",
            ));
        }
        Ok(())
    }

    /// Resolve the digest covering the current synthetic workflow evaluation policy.
    pub fn current_policy(&self) -> String {
        let mut policy = json!({"runtime":"slides-langgraph-v1","grader":"title-rubric-v1","layout_limit":self.config.layout_limit,"model":MODEL});
        if let Some(pin) = self.config.worker_trust() {
            policy["worker"] = json!(pin.digest);
        }
        digest(&policy)
    }

    /// Require any configured offline review to authorize this operation now.
    pub fn check_worker(&self) -> Result<()> {
        crate::worker_auth::admitted(&self.config.worker).map(|_| ())
    }

    /// Recheck only operations that depended on a reviewed worker. The closure
    /// retains no open database handles while the host encrypts its snapshot.
    pub fn publication_guard(&self) -> Option<impl FnOnce() -> Result<()> + Send + 'static> {
        let worker = &self.config.worker;
        if !worker
            .admission
            .as_ref()?
            .used
            .load(std::sync::atomic::Ordering::Acquire)
        {
            return None;
        }
        let worker = worker.clone();
        Some(move || crate::worker_auth::admitted(&worker).map(|_| ()))
    }

    /// Resolve the digest of the current immutable holdout configured for this studio.
    pub fn holdout_digest(&self) -> String {
        let dataset = self
            .config
            .datasets
            .iter()
            .find(|dataset| dataset.split == "holdout")
            .expect("studio configuration has exactly one holdout");
        digest(dataset)
    }

    /// Resolve a review against the authenticated project evaluation. The team
    /// index carries only summary fields and cannot supply a recipe for signing.
    pub fn review_bundle(
        &self,
        evidence: &str,
        revision: &str,
        generation: i64,
        summary: &Value,
    ) -> Result<Option<Value>> {
        let db = self.db()?;
        let Some(proof) = lookup(&db, self.project(), "evaluations", evidence)? else {
            return Ok(None);
        };
        let current = channel(&db, self.project())?;
        let holdout = self.dataset(&db, None, "holdout")?;
        self.check_worker()?;
        let valid = proof["id"] == evidence
            && proof["split"] == "holdout"
            && proof["baseline_generation"] == generation
            && current["generation"] == generation
            && proof["baseline_revision"] == current["revision"]
            && proof["revision"] == revision
            && digest(&proof["bundle"]) == revision
            && proof["policy"] == self.current_policy()
            && proof["dataset_digest"] == digest(&holdout)
            && !holdout.cases.is_empty()
            && proof["cases"] == holdout.cases.len()
            && proof["passed"] == proof["cases"]
            && ["policy", "dataset_digest", "cases", "passed", "dataset_id"]
                .iter()
                .all(|&field| summary[field] == proof[field]);
        Ok(valid.then(|| proof["bundle"].clone()))
    }

    pub(crate) fn search(&self, value: Value) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Input {
            dataset_id: Option<String>,
        }
        let input: Input = parse(value)?;
        let (dataset, baseline) = {
            let db = self.db()?;
            let dataset = self.dataset(&db, input.dataset_id.as_deref(), "development")?;
            let baseline: Bundle = parse(channel(&db, self.project())?["bundle"].clone())?;
            (dataset, baseline)
        };
        if dataset.split != "development" {
            return Err(Error::new(
                "POLICY_DENIED",
                "Search may use development evidence only",
            ));
        }
        let prompts = [DESCRIPTIVE, SHORT].into_iter().filter(|p| {
            self.config
                .available_prompts
                .iter()
                .any(|approved| approved == p)
        });
        let candidates: Vec<_> = prompts
            .flat_map(|instruction| {
                [true, false]
                    .map(|include| baseline.patched(Some(instruction.to_owned()), Some(include)))
            })
            .collect();
        if candidates.is_empty() {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Search requires an approved grid instruction",
            ));
        }
        self.check_budget(
            dataset
                .cases
                .iter()
                .map(|c| c.entry.inferences())
                .sum::<usize>()
                * candidates.len(),
        )?;
        let trials = candidates
            .iter()
            .map(|candidate| self.score(&dataset, &baseline, candidate, false))
            .collect::<Result<Vec<_>>>()?;
        let winner = trials
            .iter()
            .enumerate()
            .max_by_key(|(i, t)| {
                (
                    t["passed"].as_u64().unwrap_or_default(),
                    std::cmp::Reverse(*i),
                )
            })
            .map(|(_, trial)| trial)
            .expect("nonempty search");
        let id = Uuid::new_v4().to_string();
        let report = json!({"id":id,"dataset_id":dataset.id,"dataset_version":dataset.version,"winner":winner,"trials":trials});
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        for (bundle, trial) in candidates.iter().zip(&trials) {
            put(
                &tx,
                self.project(),
                "bundles",
                &digest(bundle),
                &json!(bundle),
            )?;
            put(
                &tx,
                self.project(),
                "evaluations",
                trial["id"].as_str().expect("evaluation id"),
                trial,
            )?;
        }
        put(&tx, self.project(), "search", &id, &report)?;
        tx.commit()?;
        Ok(report)
    }

    pub(crate) fn transition(&self, value: Value, if_match: Option<u64>) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Input {
            action: String,
            revision: Option<String>,
            expected_generation: Option<u64>,
            expected_revision: Option<String>,
            evidence_id: Option<String>,
        }
        let input: Input = parse(value)?;
        let expected = input.expected_generation.or(if_match).ok_or_else(|| {
            Error::new("PRECONDITION_REQUIRED", "Provide the expected generation")
        })?;
        if if_match.is_some_and(|tag| tag != expected) {
            return Err(Error::new(
                "STALE_GENERATION",
                "If-Match and the body generation disagree",
            ));
        }
        let pin = self.channel()?;
        stale(&pin, expected, input.expected_revision.as_deref())?;
        let revision = pin["revision"].as_str().expect("pinned revision");
        let mut proof = Value::Null;
        let next = match input.action.as_str() {
            "promote" => {
                let next = input
                    .revision
                    .as_deref()
                    .ok_or_else(|| Error::new("INVALID_INPUT", "Select a saved revision"))?;
                if next == revision {
                    return Err(Error::new(
                        "INVALID_INPUT",
                        "This revision is already active",
                    ));
                }
                let (dataset, baseline, candidate) = {
                    let db = self.db()?;
                    object(&db, self.project(), "versions", next)?;
                    (
                        self.dataset(&db, None, "holdout")?,
                        self.bundle_for(&db, revision)?,
                        self.bundle_for(&db, next)?,
                    )
                };
                proof = if let Some(id) = input.evidence_id.as_ref() {
                    self.get("evaluations", id)?
                } else {
                    self.check_budget(dataset.cases.iter().map(|c| c.entry.inferences()).sum())?;
                    let mut result = self.score(&dataset, &baseline, &candidate, false)?;
                    result["baseline_generation"] = json!(expected);
                    result
                };
                self.check_worker()?;
                if proof["split"] != "holdout"
                    || proof["dataset_digest"] != digest(&dataset)
                    || proof["baseline_revision"] != revision
                    || proof["baseline_generation"] != expected
                    || proof["revision"] != next
                    || proof["policy"] != self.current_policy()
                    || proof["cases"] != dataset.cases.len()
                    || proof["passed"] != dataset.cases.len()
                {
                    return Err(Error::new(
                        "HOLDOUT_FAILED",
                        "The pinned release requires passing evidence on every current holdout case",
                    ));
                }
                next.to_owned()
            }
            "rollback" => {
                let audit = self.get("audit", &expected.to_string())?;
                let old = audit["previous"].as_str().ok_or_else(|| {
                    Error::new(
                        "ROLLBACK_UNAVAILABLE",
                        "No immediately previous revision is available",
                    )
                })?;
                if input
                    .revision
                    .as_deref()
                    .is_some_and(|target| target != old)
                {
                    return Err(Error::new(
                        "ROLLBACK_UNAVAILABLE",
                        "Select the immediately previous compatible revision",
                    ));
                }
                old.to_owned()
            }
            _ => return Err(Error::new("INVALID_INPUT", "Choose promote or rollback")),
        };
        let mut db = self.db()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let project = self.project();
        let pinned = channel(&tx, project)?;
        stale(&pinned, expected, Some(revision))?;
        self.bundle_for(&tx, &next)?.validate(&self.config)?;
        let updated = tx.execute(
            "UPDATE studio_channels SET revision=?1,generation=generation+1 WHERE project=?2 AND revision=?3 AND generation=?4",
            params![next, project, revision, expected as i64],
        )?;
        if updated != 1 {
            return Err(Error::new(
                "STALE_GENERATION",
                "The production generation changed",
            ));
        }
        if let Some(id) = proof["id"].as_str() {
            put(&tx, project, "evaluations", id, &proof)?;
        }
        put(
            &tx,
            project,
            "audit",
            &(expected + 1).to_string(),
            &json!({
                "generation":expected+1,"action":input.action,"previous":revision,"revision":next,
                "evidence_id":proof["id"],"created_at":now(),
            }),
        )?;
        let result = channel(&tx, project)?;
        tx.commit()?;
        Ok(result)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    instruction: Option<String>,
    include_audience: Option<bool>,
    draft_id: Option<String>,
    revision: Option<String>,
    target: Option<String>,
}

impl Edit {
    fn validate(&self) -> Result<()> {
        let referenced = self.draft_id.is_some() || self.revision.is_some();
        let inline = self.instruction.is_some() || self.include_audience.is_some();
        if self
            .target
            .as_deref()
            .is_some_and(|target| target != TARGET)
        {
            return Err(Error::new(
                "UNKNOWN_BINDING",
                "Select the exact slides/title#title.instruction binding",
            ));
        }
        if referenced && inline || self.draft_id.is_some() && self.revision.is_some() {
            return Err(Error::new(
                "INVALID_INPUT",
                "Choose one immutable revision, one draft, or one inline patch",
            ));
        }
        Ok(())
    }
}

fn decoded(body: &str) -> Result<Value> {
    serde_json::from_str(body).map_err(|e| Error::new("STORAGE_ERROR", e.to_string()))
}

fn lookup(db: &Connection, project: &str, kind: &str, id: &str) -> Result<Option<Value>> {
    db.query_row(
        "SELECT body FROM studio_objects WHERE project=?1 AND kind=?2 AND id=?3",
        params![project, kind, id],
        |row| row.get::<_, String>(0),
    )
    .optional()?
    .map(|body| decoded(&body))
    .transpose()
}

fn object(db: &Connection, project: &str, kind: &str, id: &str) -> Result<Value> {
    lookup(db, project, kind, id)?
        .ok_or_else(|| Error::new("NOT_FOUND", "The requested project object does not exist"))
}

fn put(db: &Connection, project: &str, kind: &str, id: &str, body: &Value) -> Result<bool> {
    Ok(db.execute(
        "INSERT OR IGNORE INTO studio_objects VALUES(?1,?2,?3,?4)",
        params![project, kind, id, body.to_string()],
    )? == 1)
}

fn list(db: &Connection, project: &str, kind: &str, limit: usize) -> Result<Vec<Value>> {
    let mut query = db.prepare(
        "SELECT body FROM studio_objects WHERE project=?1 AND kind=?2 ORDER BY rowid DESC LIMIT ?3",
    )?;
    query
        .query_map(params![project, kind, limit as i64], |row| {
            row.get::<_, String>(0)
        })?
        .map(|row| decoded(&row?))
        .collect()
}

fn channel(db: &Connection, project: &str) -> Result<Value> {
    let (generation, revision) = db.query_row(
        "SELECT generation,revision FROM studio_channels WHERE project=?1",
        params![project],
        |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
    )?;
    let bundle = object(db, project, "bundles", &revision)?;
    Ok(json!({"generation":generation,"revision":revision,"bundle":bundle}))
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn stale(pin: &Value, expected: u64, revision: Option<&str>) -> Result<()> {
    if pin["generation"] != expected || revision.is_some_and(|r| pin["revision"] != r) {
        return Err(Error::new(
            "STALE_GENERATION",
            "The expected production pin is stale",
        ));
    }
    Ok(())
}

fn score_case(case: &Case, arm: &Value) -> Value {
    let title = arm["result"]["title"].as_str().unwrap_or_default();
    let fits = arm["result"]["layout"] == "single line";
    let audience_kept = title
        .to_lowercase()
        .contains(&case.entry.audience.to_lowercase());
    let topic_kept = title
        .to_lowercase()
        .contains(&case.entry.topic().to_lowercase());
    let label_match = case.label.as_deref().is_none_or(|label| label == title);
    let passed = arm["visited"] == true
        && !title.is_empty()
        && fits
        && audience_kept
        && topic_kept
        && label_match;
    json!({
        "id":case.id,"topic":case.entry.topic(),"audience":case.entry.audience,"title":title,"label":case.label,
        "fits":fits,"audience_kept":audience_kept,"topic_kept":topic_kept,"label_match":label_match,
        "passed":passed,"result":arm["result"],"cost_usd":arm["cost_usd"],"latency_ms":arm["latency_ms"],
    })
}
