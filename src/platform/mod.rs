//! Generic workflow registry and transactional local execution control plane.

mod adoption;
mod authoring;
mod bindings;
mod components;
mod evaluation;
mod lifecycle;
mod observations;
mod release;
mod retention;
mod runtime;
mod traces;

use crate::{Error, Result, Service, core::digest};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    fs,
    time::{Instant, SystemTime, UNIX_EPOCH},
};
use uuid::Uuid;

/// Exclusive cursor for newest-first lists. Clients can request up to 100 records per page.
#[derive(serde::Deserialize, serde::Serialize, Default)]
pub struct HistoryQuery {
    limit: Option<u32>,
    run: Option<String>,
    revision: Option<u64>,
    since: Option<u64>,
    until: Option<u64>,
    binding: Option<String>,
    outcome: Option<String>,
    workflow_version: Option<String>,
    cursor: Option<String>,
    path: Option<String>,
    turn: Option<u64>,
    visit: Option<u64>,
    attempt: Option<u64>,
    fidelity: Option<String>,
}

impl HistoryQuery {
    /// Apply attempt selectors equally to local and authenticated invocation histories.
    pub fn calls(&self, mut calls: Value) -> Result<Value> {
        if self.turn == Some(0)
            || self.visit == Some(0)
            || self.attempt == Some(0)
            || self.path.as_deref().is_some_and(str::is_empty)
            || self
                .fidelity
                .as_deref()
                .is_some_and(|s| !matches!(s, "metadata" | "exact"))
        {
            return Err(invalid(
                "Choose positive turn, visit and attempt values, a nonempty path and metadata or exact fidelity",
            ));
        }
        if let Some(rows) = calls.as_array_mut() {
            rows.retain(|call| {
                self.path.as_ref().is_none_or(|path| call["path"] == *path)
                    && self.visit.is_none_or(|visit| {
                        call["visit"] == visit || visit == 1 && call["id"] == "demo-title"
                    })
                    && self.turn.is_none_or(|turn| call["turn"] == turn)
                    && self
                        .attempt
                        .is_none_or(|attempt| call["attempt"] == attempt)
                    && self
                        .fidelity
                        .as_ref()
                        .is_none_or(|fidelity| call["fidelity"] == *fidelity)
            });
        }
        Ok(calls)
    }
}

const RESOURCES: &[&str] = &[
    "versions",
    "branches",
    "binding-renames",
    "binding-archives",
    "binding-decisions",
    "merges",
    "rollouts",
    "revocations",
    "observations",
    "graphs",
    "plans",
    "runs",
    "datasets",
    "experiments",
    "reviews",
    "exceptions",
    "exception-decisions",
    "signoffs",
    "incidents",
    "followups",
    "decisions",
    "environments",
    "audit",
];

impl Service {
    /// Bind each team preview to the authenticated tenant, even when two tenants
    /// register identical inputs under the same project, actor and branch names.
    pub async fn dispatch_component_revision(
        self,
        workflow: &str,
        input: Value,
        actor: &str,
        key: &str,
        tenant: &str,
    ) -> Result<Value> {
        let path = format!("workflows/{}/component-revisions", identifier(workflow)?);
        dispatch_scoped(
            self,
            "POST",
            &path,
            input,
            actor,
            key,
            Scope::Revision(tenant.to_owned()),
        )
        .await
    }

    /// Inspect only the registrations a tenant's trusted source authority allows.
    /// An empty set grants no access. Only installations without a grant file use None.
    pub async fn dispatch_component_impact(
        self,
        component: &str,
        visible: Option<BTreeSet<String>>,
    ) -> Result<Value> {
        let path = format!("components/{}/impact", identifier(component)?);
        dispatch_scoped(
            self,
            "GET",
            &path,
            Value::Null,
            "",
            "",
            Scope::Impact(visible),
        )
        .await
    }

    /// Look up only a registration already in this host's authenticated store.
    /// Inspect before dispatch, since catalog discovery may register in scratch.
    pub fn stored_workflow(&self, id: &str) -> Result<Option<Value>> {
        let db = self.db()?;
        if !db.table_exists(None, "platform_objects")? {
            return Ok(None);
        }
        get_optional(&db, &self.config.project, "", "workflows", id)
    }
}

/// Dispatch a platform endpoint within a service already scoped by its caller.
pub async fn dispatch(
    service: Service,
    method: &str,
    path: &str,
    input: Value,
    actor: &str,
    key: &str,
    team: bool,
) -> Result<Value> {
    let scope = if team { Scope::Team } else { Scope::Local };
    dispatch_scoped(service, method, path, input, actor, key, scope).await
}

// Team component visibility comes only from the host. Never take it from HTTP fields.
enum Scope {
    Local,
    Team,
    Impact(Option<BTreeSet<String>>),
    Revision(String),
}

/// Normalize equivalent editor encodings before constructing a durable receipt.
pub fn normalize_component_revision(input: Value) -> Result<Value> {
    components::normalize_revision(input)
}

async fn dispatch_scoped(
    service: Service,
    method: &str,
    path: &str,
    input: Value,
    actor: &str,
    key: &str,
    scope: Scope,
) -> Result<Value> {
    let team = !matches!(scope, Scope::Local);
    if matches!(scope, Scope::Team)
        && (path.starts_with("components/")
            || method == "POST" && path.ends_with("/component-revisions"))
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Component operations require authenticated scope",
        ));
    }
    let input = if method == "POST"
        && matches!(
            path.split('/').collect::<Vec<_>>().as_slice(),
            ["workflows", _, "component-revisions"]
        ) {
        normalize_component_revision(input)?
    } else {
        input
    };
    let permit = if method == "POST" {
        Some(
            service
                .work
                .clone()
                .acquire_owned()
                .await
                .map_err(|_| Error::new("WORKER_ERROR", "Workers are unavailable"))?,
        )
    } else {
        None
    };
    let (method, path, actor, key) = (
        method.to_owned(),
        path.to_owned(),
        actor.to_owned(),
        key.to_owned(),
    );
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let mut db = Connection::open(&service.config.database)?;
        db.busy_timeout(std::time::Duration::from_secs(20))?;
        db.execute_batch(
            "CREATE TABLE IF NOT EXISTS platform_objects (
                project TEXT NOT NULL, workflow TEXT NOT NULL, resource TEXT NOT NULL,
                id TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(project,workflow,resource,id));
             CREATE INDEX IF NOT EXISTS trace_run_order ON platform_objects(
                project,workflow,json_extract(value,'$.event.run'),json_extract(value,'$.offset'))
                WHERE resource='trace_events';
             CREATE INDEX IF NOT EXISTS trace_search_time ON platform_objects(
                project,workflow,json_extract(value,'$.accepted_at'),json_extract(value,'$.outcome'),json_extract(value,'$.workflow_version'))
                WHERE resource='trace_index';
             CREATE INDEX IF NOT EXISTS trace_search_binding ON platform_objects(
                project,workflow,json_extract(value,'$.binding'),json_extract(value,'$.event.run'),json_extract(value,'$.revision'))
                WHERE resource='trace_events';
             CREATE TABLE IF NOT EXISTS platform_receipts (
                project TEXT NOT NULL, actor TEXT NOT NULL, key TEXT NOT NULL,
                fingerprint TEXT NOT NULL, response TEXT NOT NULL, workflow TEXT, operation TEXT, PRIMARY KEY(project,actor,key));
             CREATE TRIGGER IF NOT EXISTS no_retired_version BEFORE INSERT ON platform_objects
             WHEN NEW.resource='versions' AND EXISTS (
                 SELECT 1 FROM platform_objects WHERE project=NEW.project AND workflow=NEW.workflow
                 AND resource='revision_tombstones' AND id=NEW.id)
             BEGIN SELECT RAISE(ABORT,'Revision has been retired'); END;",
        )?;
        let has_column = |db: &Connection, column: &str| db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('platform_receipts') WHERE name=?1)", [column], |row| row.get::<_,bool>(0),
        );
        if !has_column(&db,"workflow")? || !has_column(&db,"operation")? {
            let schema = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
            if !has_column(&schema,"operation")? { schema.execute("ALTER TABLE platform_receipts ADD COLUMN operation TEXT",[])?; }
            if !has_column(&schema,"workflow")? { schema.execute("ALTER TABLE platform_receipts ADD COLUMN workflow TEXT",[])?; }
            schema.commit()?;
        }
        let project = &service.config.project;
        let parts: Vec<_> = path.split('/').collect();
        let visible = match &scope {
            Scope::Impact(allowed) => allowed.as_ref(),
            _ => None,
        };
        // Never let a missing unrelated catalog file disclose an invisible
        // registration through a component request or block emergency revocation.
        let requested = match parts.as_slice() {
            ["workflows",workflow,"component-revisions"|"component-states"|"component-sources",..] => Some(*workflow),
            ["workflows",workflow,..] if service.governance.is_some() => Some(*workflow),
            _ => None,
        };
        if !service.config.platform.workflows.is_empty() {
            let pending = service.config.platform.workflows.iter().filter_map(|(id,path)| {
                if visible.is_some_and(|ids| !ids.contains(id)) { return None; }
                if requested.is_some_and(|workflow| workflow != id) { return None; }
                match get_optional(&db, project, "", "workflows", id) {
                    Ok(None) => match lifecycle::tombstone(&db,project,id) {
                        Ok(None) => Some(Ok((id,path))),
                        Ok(Some(_)) => None,
                        Err(error) => Some(Err(error)),
                    },
                    Err(error) => Some(Err(error)),
                    Ok(Some(_)) => None,
                }
            }).collect::<Result<Vec<_>>>()?;
            if !pending.is_empty() {
                let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
                for (id,path) in pending {
                    if get_optional(&tx, project, "", "workflows", id)?.is_none()
                        && lifecycle::tombstone(&tx,project,id)?.is_none() {
                        let raw = fs::read(path).map_err(|_| Error::new("CONFIG_ERROR", format!("Cannot read configured workflow {id}")))?;
                        release::governance::check_catalog(&service,id,&raw)?;
                        let manifest = crate::decode_platform_document(&raw).map_err(|e| Error::new("CONFIG_ERROR", e.message))?;
                        register(&tx, &service, json!({"id":id,"name":manifest["name"].as_str().unwrap_or(id),"manifest":manifest}), "config", true)?;
                    }
                }
                tx.commit()?;
            }
        }
        if method == "GET" {
            let snapshot=db.transaction()?;
            if let ["components", component, "impact"] = parts.as_slice() {
                return components::impact(&snapshot, project, identifier(component)?, visible);
            }
            if let ["workflows", id, "bindings"] = parts.as_slice() {
                lifecycle::refuse_erased(&snapshot,project,id)?;
                let workflow = get(&snapshot, project, "", "workflows", identifier(id)?)?;
                runtime::discovery::verify(&workflow["manifest"], &workflow["discovery"])?;
                return bindings::directory(&Store {db:&snapshot, project, id, workflow, service:&service, actor:&actor, team, started: Instant::now()});
            }
            return read(&snapshot, project, &parts,&input);
        }
        if method != "POST" { return Err(missing()); }
        if key.is_empty() { return Err(Error::new("PRECONDITION_REQUIRED", "Supply Idempotency-Key")); }
        if key.len() > 200 { return Err(invalid("Idempotency key exceeds 200 bytes")); }
        let workflow_scope = match parts.as_slice() {
            ["workflows"] => input["id"].as_str().map(str::to_owned),
            ["workflows",workflow,..] => Some((*workflow).to_owned()),
            _ => None,
        };
        let erasing = matches!(parts.as_slice(),["workflows",_,"erase"]);
        let collecting = matches!(parts.as_slice(),["workflows",_,"revision-collect"]);
        if let ["workflows",id,"revision-scan"|"revision-collect"] = parts.as_slice()
            && !service.config.platform.revision_retention.as_ref().is_some_and(|p| p.workflows.contains(*id)) {
            return Err(Error::new("POLICY_DENIED","Revision collection is disabled for this workflow"));
        }
        if erasing || collecting { db.pragma_update(None,"secure_delete","ON")?; }
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let fingerprint = digest(&json!([path, input]));
        if !erasing && let Some(workflow) = &workflow_scope { lifecycle::refuse_erased(&tx,project,workflow)?; }
        if !key.is_empty() {
            let receipt = tx.query_row(
                "SELECT fingerprint,response FROM platform_receipts WHERE project=?1 AND actor=?2 AND key=?3",
                params![project,actor,key], |row| Ok((row.get::<_,String>(0)?,row.get::<_,String>(1)?))
            ).optional()?;
            if let Some((stored,response)) = receipt {
                if stored != fingerprint {return Err(Error::new("CONFLICT", "Idempotency key already belongs to a different request"))}
                let cached:Value=decode(&response)?;
                if cached.is_null() { return Err(Error::new("RECEIPT_RETIRED","The cached response was retired")); }
                if let ["workflows",id,"resolve"]=parts.as_slice() {
                    let workflow=get(&tx,project,"","workflows",id)?;
                    let store = Store { db:&tx, project, id, workflow, service:&service, actor:&actor, team, started:Instant::now() };
                    release::validate_receipt(&store,&cached)?;
                }
                return Ok(cached)
            }
        }
        let response = match parts.as_slice() {
            ["workflows"] => register(&tx, &service, input, &actor, false)?,
            ["workflows", id, endpoint] => {
                lifecycle::refuse_erased(&tx,project,id)?;
                let workflow = get(&tx, project, "", "workflows", id)?;
                if matches!(*endpoint, "plans"|"runs"|"experiments"|"optimize"|"versions"|"component-revisions"|"revision-scan"|"revision-collect"|"binding-renames"|"binding-archives"|"binding-decisions"|"merge"|"reviews"|"exceptions"|"exception-decisions"|"signoffs"|"followups"|"transitions"|"resolve") {
                    runtime::discovery::verify(&workflow["manifest"], &workflow["discovery"])?;
                }
                let store = Store { db:&tx, project, id, workflow, service:&service, actor:&actor, team, started: Instant::now() };
                if input.get("binding_resolution").is_some()
                    || input.get("binding").is_some() && !matches!(*endpoint, "plans"|"experiments"|"optimize"|"events:batch") {
                    return Err(invalid("Only a prompt plan or study accepts a public binding name"));
                }
                if *endpoint != "plans" && input.get("edit_scope").is_some() {
                    return Err(invalid("Visit edits are supported only on run plans"));
                }
                if matches!(*endpoint, "revision-scan" | "revision-collect") {
                    release::governance::verify_registration(&store)?;
                }
                let response = match *endpoint {
                    "versions" => create_version(&store, input, Some(&key))?,
                    "revision-scan" => retention::scan(&store, input)?,
                    "revision-collect" => retention::collect(&store, input)?,
                    "component-revisions" => components::propose(&store, input, match &scope {
                        Scope::Revision(tenant) => Some(tenant.as_str()),
                        _ => None,
                    })?,
                    "binding-archives" => bindings::propose_archive(&store, input)?,
                    "binding-renames" => bindings::propose(&store, input)?,
                    "binding-decisions" => bindings::decide(&store, input)?,
                    "branches" => create_branch(&store, input)?,
                    "merge" => authoring::merge(&store, input)?,
                    "observations" => observations::capture(&store,input)?,
                    "events:batch" => traces::capture(&store,input)?,
                    "plans" => runtime::create_plan(&store, input)?,
                    "runs" => runtime::execute_plan(&store, input)?,
                    "datasets" => evaluation::create_dataset(&store, input)?,
                    "experiments" | "optimize" => evaluation::experiment(&store, input, &key)?,
                    "exceptions" => release::governance::exceptions::request(&store, input)?,
                    "exception-decisions" => release::governance::exceptions::decide(&store, input)?,
                    "signoffs" => release::governance::signoff(&store, input)?,
                    "followups" => release::governance::followup(&store, input)?,
                    "reviews" => release::review(&store, input)?,
                    "transitions" => release::transition(&store, input)?,
                    "telemetry" => release::telemetry(&store,input)?,
                    "revoke" => release::revoke(&store,input)?,
                    "resolve" => release::resolve(&store, input.clone())?,
                    "erasure-plan" => lifecycle::plan(&store,input.clone())?,
                    "erase" => lifecycle::erase(&store,input.clone())?,
                    "diff" => compare(&store, input)?,
                    _ => return Err(missing()),
                };
                release::governance::record(&store,endpoint,&key,&response)?;
                response
            }
            _ => return Err(missing()),
        };
        if !key.is_empty() {
            tx.execute("INSERT INTO platform_receipts(project,actor,key,fingerprint,response,workflow,operation) VALUES (?1,?2,?3,?4,?5,?6,?7)",
                params![project,actor,key,fingerprint,response.to_string(),workflow_scope,parts.last()])?;
        }
        tx.commit()?;
        if erasing || collecting {
            // Readers with a prior WAL snapshot may defer reclamation. The tombstone already fences future access.
            db.execute_batch("PRAGMA wal_checkpoint(TRUNCATE)")?;
        }
        Ok(response)
    }).await.map_err(|_| Error::new("WORKER_ERROR", "Platform operation could not complete"))?
}

struct Store<'a> {
    db: &'a Connection,
    project: &'a str,
    id: &'a str,
    workflow: Value,
    service: &'a Service,
    actor: &'a str,
    team: bool,
    started: Instant,
}

impl Store<'_> {
    fn get(&self, resource: &str, id: &str) -> Result<Value> {
        get(self.db, self.project, self.id, resource, id)
    }

    fn optional(&self, resource: &str, id: &str) -> Result<Option<Value>> {
        get_optional(self.db, self.project, self.id, resource, id)
    }

    fn put(&self, resource: &str, value: &Value) -> Result<()> {
        put(
            self.db,
            self.project,
            self.id,
            resource,
            required_str(value, "id")?,
            value,
        )
    }

    fn replace(&self, resource: &str, value: &Value) -> Result<()> {
        self.db.execute("UPDATE platform_objects SET value=?1 WHERE project=?2 AND workflow=?3 AND resource=?4 AND id=?5",
            params![value.to_string(),self.project,self.id,resource,required_str(value,"id")?])?;
        Ok(())
    }

    fn items(&self, resource: &str) -> Result<Vec<Value>> {
        list(self.db, self.project, self.id, resource)
    }
}

fn read(db: &Connection, project: &str, path: &[&str], query: &Value) -> Result<Value> {
    match path {
        ["workflows"] => Ok(json!({"items": list(db,project,"","workflows")?})),
        ["workflows", id, "tombstone"] => {
            lifecycle::tombstone(db, project, id)?.ok_or_else(missing)
        }
        ["workflows", id, ..] if lifecycle::tombstone(db, project, id)?.is_some() => Err(
            Error::new("WORKFLOW_ERASED", "This workflow was permanently erased"),
        ),
        ["workflows", id] => get(db, project, "", "workflows", id),
        ["workflows", id, "component-states", version] => {
            components::state(db, project, identifier(id)?, identifier(version)?)
        }
        ["workflows", id, "component-sources", version, component] => components::source(
            db,
            project,
            identifier(id)?,
            identifier(version)?,
            identifier(component)?,
        ),
        ["workflows", workflow, resource @ ("traces" | "fragments")] => {
            traces::read_trace(db, project, workflow, resource, query)
        }
        ["workflows", workflow, resource] if RESOURCES.contains(resource) => {
            get(db, project, "", "workflows", workflow)?;
            if !query["limit"].is_null() || !query["cursor"].is_null() {
                return page(db, project, workflow, resource, query);
            }
            let items = list(db, project, workflow, resource)?
                .into_iter()
                .map(|value| public_resource(resource, value))
                .collect::<Vec<_>>();
            Ok(json!({"items":items}))
        }
        ["workflows", workflow, resource, id] if RESOURCES.contains(resource) => {
            get(db, project, workflow, resource, id).map(|value| public_resource(resource, value))
        }
        _ => Err(missing()),
    }
}

fn page(
    db: &Connection,
    project: &str,
    workflow: &str,
    resource: &str,
    query: &Value,
) -> Result<Value> {
    let count = query["limit"].as_u64().unwrap_or(25);
    if !(1..=100).contains(&count) {
        return Err(invalid("Choose a limit from 1 to 100"));
    }
    let upper=match query["cursor"].as_str(){
        None=>i64::MAX,
        Some(id)=>db.query_row("SELECT rowid FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource=?3 AND id=?4",
           params![project,workflow,resource,id],|row|row.get(0)).optional()?.ok_or_else(||invalid("Cursor is not in this collection"))?
    };
    let mut stmt=db.prepare("SELECT id,value FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource=?3 AND rowid<?4 ORDER BY rowid DESC LIMIT ?5")?;
    let mut rows = stmt.query(params![
        project,
        workflow,
        resource,
        upper,
        count as i64 + 1
    ])?;
    let mut items = vec![];
    let mut last = Value::Null;
    let mut next = Value::Null;
    while let Some(row) = rows.next()? {
        if items.len() == count as usize {
            next = last;
            break;
        }
        last = json!(row.get::<_, String>(0)?);
        items.push(public_resource(
            resource,
            decode(&row.get::<_, String>(1)?)?,
        ));
    }
    Ok(json!({"items":items,"next_cursor":next}))
}

fn public_resource(resource: &str, mut value: Value) -> Value {
    if resource == "datasets" && value["split"] == "holdout" {
        value
            .as_object_mut()
            .expect("dataset object")
            .remove("cases");
    }
    value
}

fn register(
    db: &Connection,
    service: &Service,
    input: Value,
    actor: &str,
    trusted: bool,
) -> Result<Value> {
    known_fields(
        &input,
        "workflow registration",
        &["id", "name", "manifest", "context", "origin"],
    )?;
    let id = identifier(required_str(&input, "id")?)?;
    let project = &service.config.project;
    lifecycle::refuse_erased(db, project, id)?;
    if get_optional(db, project, "", "workflows", id)?.is_some() {
        return Err(Error::new(
            "CONFLICT",
            "Workflow ID has already been registered",
        ));
    }
    let manifest = input
        .get("manifest")
        .filter(|value| value.is_object())
        .ok_or_else(|| invalid("manifest must be an object"))?;
    if manifest["id"] != id {
        return Err(invalid("manifest.id must match the workflow ID"));
    }
    let origin = authoring::git_origin(&input)?;
    let (manifest, dependencies) = authoring::lock(manifest.clone())?;
    let discovery = runtime::invoke(service, &json!({"op":"validate","workflow":manifest}))?;
    if discovery["workflow_digest"] != digest(&manifest) {
        return Err(invalid(
            "Workflow cannot be represented identically in both runtimes",
        ));
    }
    runtime::discovery::verify(&manifest, &discovery)?;
    let context = input.get("context").cloned().unwrap_or_else(|| json!({}));
    let workflow = json!({"id":id,"format":1,"name":input["name"].as_str().unwrap_or(id),"manifest":manifest,
        "lock":dependencies,"origin":origin,"discovery":discovery,"default_version":version_id(&discovery["workflow_digest"],&context,None),"created_at":now(),"actor":actor,"trusted_catalog":trusted});
    let store = Store {
        db,
        project,
        id,
        workflow,
        service,
        actor,
        team: false,
        started: Instant::now(),
    };
    runtime::validate_context(&store, &context)?;
    let version = version_document(&store, &context, None, actor);
    store.put("versions", &version)?;
    store.put(
        "branches",
        &json!({"id":"main","version":version["id"],"generation":1,"created_at":now()}),
    )?;
    put(db, project, "", "workflows", id, &store.workflow)?;
    Ok(store.workflow)
}

fn version_id(workflow_digest: &Value, context: &Value, parent: Option<&str>) -> String {
    digest(&json!({"workflow_digest":workflow_digest,"context":context,"parent_version":parent}))
}

fn version_document(store: &Store, context: &Value, parent: Option<&str>, actor: &str) -> Value {
    let workflow_digest = &store.workflow["discovery"]["workflow_digest"];
    json!({"id":version_id(workflow_digest,context,parent),"workflow_digest":workflow_digest,"context":context,
        "effective_context":effective_context(store,context),"parent_version":parent,"actor":actor,"created_at":now()})
}

fn effective_context(store: &Store, overrides: &Value) -> Value {
    let mut result = json!({});
    if let Some(agents) = store.workflow["discovery"]["agents"].as_array() {
        for agent in agents {
            let Some(id) = agent["id"].as_str() else {
                continue;
            };
            if let Some(calls) = agent["calls"].as_array() {
                for call in calls {
                    let Some(call_id) = call["id"].as_str() else {
                        continue;
                    };
                    let mut context = call["context"].as_object().cloned().unwrap_or_default();
                    if let Some(edits) = overrides[id][call_id].as_object() {
                        context.extend(edits.clone());
                    }
                    result[id][call_id] = json!(context);
                }
            }
        }
    }
    result
}

fn save_version(store: &Store, context: &Value, parent: Option<&str>) -> Result<Value> {
    if let Some(parent) = parent {
        adoption::check_edit(store, &store.get("versions", parent)?, context)?;
    }
    let version = version_document(store, context, parent, store.actor);
    let id = required_str(&version, "id")?;
    if let Some(existing) = store.optional("versions", id)? {
        return Ok(existing);
    }
    store.put("versions", &version)?;
    Ok(version)
}

fn create_version(store: &Store, input: Value, key: Option<&str>) -> Result<Value> {
    known_fields(
        &input,
        "version request",
        &["context", "parent_version", "branch", "expected_generation"],
    )?;
    let branch = match input.get("branch") {
        None | Some(Value::Null) if input.get("expected_generation").is_none() => None,
        Some(Value::String(name)) => {
            let revision = store.get("branches", identifier(name)?)?;
            require_generation(&input, &revision)?;
            Some(revision)
        }
        _ => {
            return Err(invalid(
                "branch and expected_generation must be supplied together",
            ));
        }
    };
    let parent = input["parent_version"]
        .as_str()
        .or_else(|| {
            branch
                .as_ref()
                .and_then(|branch| branch["version"].as_str())
        })
        .or_else(|| store.workflow["default_version"].as_str())
        .expect("default version");
    store.get("versions", parent)?;
    if branch
        .as_ref()
        .is_some_and(|branch| branch["version"] != parent)
    {
        return Err(Error::new(
            "STALE_GENERATION",
            "Parent version is no longer the branch head",
        ));
    }
    let context = &input["context"];
    runtime::validate_context(store, context)?;
    if branch.is_none() {
        adoption::check_detached(store, context)?;
    }
    let track = branch.is_none()
        && store
            .service
            .config
            .platform
            .revision_retention
            .as_ref()
            .is_some_and(|policy| policy.workflows.contains(store.id));
    if track {
        release::governance::verify_registration(store)?;
    }
    let existing = track
        && store
            .optional(
                "versions",
                &version_id(
                    &store.workflow["discovery"]["workflow_digest"],
                    context,
                    Some(parent),
                ),
            )?
            .is_some();
    let mut version = save_version(store, context, Some(parent))?;
    if track {
        record_detached_save(
            store,
            &version,
            key.ok_or_else(|| invalid("Missing detached receipt key"))?,
            existing,
        )?;
    }
    if let Some(mut branch) = branch {
        branch["generation"] = json!(require_generation(&input, &branch)? + 1);
        branch["version"] = version["id"].clone();
        store.replace("branches", &branch)?;
        version["branch"] = branch;
    }
    Ok(version)
}

/// Never infer provenance from a historical response that resembles a version.
fn record_detached_save(store: &Store, version: &Value, key: &str, existing: bool) -> Result<()> {
    let id = required_str(version, "id")?;
    let receipt = digest(&json!([store.actor, key, version]));
    if !existing {
        return store.put(
            "revision_origins",
            &json!({
                "id":id, "document_digest":digest(version), "receipts":[receipt]
            }),
        );
    }
    let Some(mut origin) = store.optional("revision_origins", id)? else {
        return Ok(());
    };
    let mut hashes: Vec<String> = serde_json::from_value(origin["receipts"].clone())
        .map_err(|_| Error::new("STORAGE_ERROR", "Invalid revision provenance"))?;
    hashes.push(receipt);
    hashes.sort_unstable();
    origin["receipts"] = json!(hashes);
    store.replace("revision_origins", &origin)
}

fn create_branch(store: &Store, input: Value) -> Result<Value> {
    let name = identifier(required_str(&input, "name")?)?;
    let version = required_str(&input, "version")?;
    adoption::check_new_branch(store, &store.get("versions", version)?)?;
    let branch =
        json!({"id":name,"version":version,"generation":1,"created_at":now(),"actor":store.actor});
    store.put("branches", &branch)?;
    Ok(branch)
}

fn require_generation(input: &Value, current: &Value) -> Result<u64> {
    let expected = input["expected_generation"]
        .as_u64()
        .ok_or_else(|| Error::new("PRECONDITION_REQUIRED", "Supply expected_generation"))?;
    let actual = current["generation"].as_u64().unwrap_or(0);
    if expected != actual {
        return Err(Error::new(
            "STALE_GENERATION",
            format!("Expected generation {expected}, found {actual}"),
        ));
    }
    Ok(actual)
}

fn compare(store: &Store, input: Value) -> Result<Value> {
    let resource = input["resource"].as_str().unwrap_or("versions");
    let before = required_str(&input, "before")?;
    let after = required_str(&input, "after")?;
    let field = match resource {
        "versions" => "effective_context",
        "runs" => "candidate",
        _ => return Err(invalid("Compare versions or runs")),
    };
    let (left, right) = (store.get(resource, before)?, store.get(resource, after)?);
    Ok(
        json!({"resource":resource,"before":before,"after":after,"changes":diff(&left[field],&right[field])}),
    )
}

fn diff(before: &Value, after: &Value) -> Vec<Value> {
    // A completed run must retain its evidence even when a leaf-by-leaf
    // representation is too expensive. An empty JSON Pointer replaces the root.
    bounded_diff(before, after)
        .unwrap_or_else(|_| vec![json!({"op":"replace","path":"","before":before,"after":after})])
}

/// An author must be able to review every path of a component edit. Bound the
/// total amount of path text copied into the response, not just the input body.
fn bounded_diff(before: &Value, after: &Value) -> Result<Vec<Value>> {
    struct Changes {
        path: String,
        remaining: usize,
        items: Vec<Value>,
    }
    fn oversized() -> Error {
        invalid("Too many changed fields or JSON Pointer bytes for a detailed diff")
    }
    impl Changes {
        fn child(
            &mut self,
            key: &str,
            before: Option<&Value>,
            after: Option<&Value>,
        ) -> Result<()> {
            if before == after {
                return Ok(());
            }
            let prefix = self.path.len();
            if prefix + 1 + key.len() > self.remaining {
                return Err(oversized());
            }
            self.path.push('/');
            for ch in key.chars() {
                match ch {
                    '~' => self.path.push_str("~0"),
                    '/' => self.path.push_str("~1"),
                    _ => self.path.push(ch),
                }
            }
            if self.path.len() > self.remaining {
                return Err(oversized());
            }
            self.walk(before, after)?;
            self.path.truncate(prefix);
            Ok(())
        }

        fn walk(&mut self, before: Option<&Value>, after: Option<&Value>) -> Result<()> {
            match (before, after) {
                (Some(Value::Object(a)), Some(Value::Object(b))) => {
                    for key in a.keys().chain(b.keys()).collect::<BTreeSet<_>>() {
                        self.child(key, a.get(key), b.get(key))?;
                    }
                }
                (Some(Value::Array(a)), Some(Value::Array(b))) => {
                    for index in 0..a.len().max(b.len()) {
                        self.child(&index.to_string(), a.get(index), b.get(index))?;
                    }
                }
                _ => {
                    self.remaining = self
                        .remaining
                        .checked_sub(self.path.len())
                        .ok_or_else(oversized)?;
                    if self.items.len() >= 16_384 {
                        return Err(oversized());
                    }
                    let op = if before.is_none() {
                        "add"
                    } else if after.is_none() {
                        "remove"
                    } else {
                        "replace"
                    };
                    let mut change = json!({"path":self.path,"op":op});
                    if let Some(before) = before {
                        change["before"] = before.clone();
                    }
                    if let Some(after) = after {
                        change["after"] = after.clone();
                    }
                    self.items.push(change);
                }
            }
            Ok(())
        }
    }
    let mut changes = Changes {
        path: String::new(),
        remaining: 1_048_576,
        items: Vec::new(),
    };
    if before != after {
        changes.walk(Some(before), Some(after))?;
    }
    Ok(changes.items)
}

fn put(
    db: &Connection,
    project: &str,
    workflow: &str,
    resource: &str,
    id: &str,
    value: &Value,
) -> Result<()> {
    if resource == "versions"
        && get_optional(db, project, workflow, "revision_tombstones", id)?.is_some()
    {
        return Err(Error::new(
            "REVISION_RETIRED",
            "This version was permanently retired",
        ));
    }
    if db.execute(
        "INSERT OR IGNORE INTO platform_objects VALUES (?1,?2,?3,?4,?5)",
        params![project, workflow, resource, id, value.to_string()],
    )? != 1
    {
        return Err(Error::new(
            "CONFLICT",
            format!("{resource}/{id} already exists"),
        ));
    }
    Ok(())
}

fn get(db: &Connection, project: &str, workflow: &str, resource: &str, id: &str) -> Result<Value> {
    get_optional(db, project, workflow, resource, id)?.ok_or_else(missing)
}

fn get_optional(
    db: &Connection,
    project: &str,
    workflow: &str,
    resource: &str,
    id: &str,
) -> Result<Option<Value>> {
    db.query_row("SELECT value FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource=?3 AND id=?4",
        params![project,workflow,resource,id],|row| row.get::<_,String>(0)).optional()?.as_deref().map(decode).transpose()
}

fn list(db: &Connection, project: &str, workflow: &str, resource: &str) -> Result<Vec<Value>> {
    let mut query = db.prepare("SELECT value FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource=?3 ORDER BY rowid DESC")?;
    query
        .query_map(params![project, workflow, resource], |row| {
            row.get::<_, String>(0)
        })?
        .map(|row| decode(&row?))
        .collect()
}

fn decode<T: DeserializeOwned>(raw: &str) -> Result<T> {
    serde_json::from_str(raw).map_err(|e| Error::new("STORAGE_ERROR", e.to_string()))
}

fn required_str<'a>(value: &'a Value, key: &str) -> Result<&'a str> {
    value[key]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| invalid(format!("{key} must be a nonempty string")))
}

fn identifier(value: &str) -> Result<&str> {
    if value.is_empty()
        || value.len() > 100
        || !value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.'))
        || matches!(value, "." | "..")
    {
        return Err(invalid(
            "IDs must contain only letters, digits, dots, hyphens or underscores",
        ));
    }
    Ok(value)
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn new_id() -> String {
    Uuid::new_v4().to_string()
}

/// Refuse a misspelled field instead of running without it.
fn known_fields(input: &Value, kind: &str, allowed: &[&str]) -> Result<()> {
    let body = input
        .as_object()
        .ok_or_else(|| invalid(format!("Expected a {kind} object")))?;
    if let Some(field) = body.keys().find(|key| !allowed.contains(&key.as_str())) {
        return Err(invalid(format!(
            "Unknown {kind} field {field:?}. Allowed fields: {}",
            allowed.join(", ")
        )));
    }
    Ok(())
}

fn invalid(message: impl Into<String>) -> Error {
    Error::new("INVALID_INPUT", message)
}

fn missing() -> Error {
    Error::new(
        "NOT_FOUND",
        "The requested platform resource does not exist",
    )
}

#[cfg(test)]
mod diff_tests {
    use super::*;

    #[test]
    fn component_paths_are_bounded_and_run_diffs_retain_both_values() {
        let parent = "/~".repeat(1024);
        let original = json!({parent.clone():vec![1;256]});
        let revised = json!({parent.clone():vec![2;256]});
        assert_eq!(
            bounded_diff(&original, &revised).unwrap_err().code,
            "INVALID_INPUT"
        );
        let fallback = diff(&original, &revised);
        assert_eq!(
            fallback,
            vec![json!({"op":"replace","path":"","before":original,"after":revised})]
        );
        let many = json!(vec![0; 16_385]);
        assert!(bounded_diff(&json!([]), &many).is_err());
        assert!(bounded_diff(&many, &many).unwrap().is_empty());
    }

    #[test]
    fn detailed_changes_preserve_nulls_pointer_escapes_and_order() {
        let left = json!({"~a/b":[null,1],"c":null});
        let right = json!({"~a/b":[null,2,null]});
        assert_eq!(
            json!(bounded_diff(&left, &right).unwrap()),
            json!([
                {"op":"remove","path":"/c","before":null},
                {"op":"replace","path":"/~0a~1b/1","before":1,"after":2},
                {"op":"add","path":"/~0a~1b/2","after":null}
            ])
        );
    }
}
