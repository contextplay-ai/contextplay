//! Metadata-only capture and explicit observed graph projection.

use super::*;

const MAX_EVENTS_PER_BATCH: usize = 128;
const MAX_EVENTS_PER_RUN: usize = 4096;
// Some SQLite planners favor the primary key for ORDER BY id LIMIT.
const RUN_EVENTS: &str = "SELECT value FROM platform_objects INDEXED BY observation_run_order
    WHERE project=?1 AND workflow=?2 AND resource='observations' AND json_extract(value,'$.run_id')=?3
    ORDER BY id LIMIT ?4";

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Batch {
    events: Vec<Observation>,
}

/// The producer attests to framing only. Chunk contents stay with the caller.
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct StreamSummary {
    chunks: u32,
    sequence_ok: bool,
    final_seen: bool,
    exhausted: bool,
}

impl StreamSummary {
    fn accepts(&self, status: &str) -> bool {
        if self.chunks > 1_000_000_000 || self.chunks == 0 && (self.final_seen || !self.sequence_ok)
        {
            return false;
        }
        let finished = self.exhausted && self.final_seen && self.sequence_ok;
        match status {
            "complete" => finished,
            "incomplete" => !finished,
            // The caller or cleanup can still fail after the last pull.
            "error" | "cancelled" => true,
            _ => false,
        }
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Observation {
    format: u8,
    id: String,
    run_id: String,
    invocation_id: String,
    attempt: u16,
    framework: String,
    kind: String,
    boundary: String,
    fidelity: String,
    path: Vec<String>,
    status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    task_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    checkpoint_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    parent_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    session_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    native_event_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    requested_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    observed_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    request_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    messages_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    duration_ms: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    stream: Option<StreamSummary>,
}

fn label(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._:/@-".contains(&byte))
        && !value.starts_with("sk-")
        && !value.starts_with("AIza")
}

fn application_recorder(framework: &str) -> bool {
    matches!(framework, "go" | "jvm")
}

fn credential_segment(label: &str) -> bool {
    // Observe the same component boundaries as both native SDKs.
    let bytes = label.as_bytes();
    bytes.iter().enumerate().any(|(index, _)| {
        (index == 0 || !bytes[index - 1].is_ascii_alphanumeric())
            && (bytes[index..]
                .get(..3)
                .is_some_and(|s| s.eq_ignore_ascii_case(b"sk-"))
                || bytes[index..]
                    .get(..4)
                    .is_some_and(|s| s.eq_ignore_ascii_case(b"aiza")))
    })
}

impl Observation {
    fn valid_outcome(&self) -> bool {
        let Some(stream) = &self.stream else {
            return matches!(
                self.status.as_str(),
                "complete" | "error" | "cancelled" | "attempted" | "synthetic" | "unknown"
            );
        };
        application_recorder(&self.framework)
            && self.kind == "provider"
            && self.boundary == "client_request"
            && self.request_digest.is_none()
            && self.messages_digest.is_none()
            && stream.accepts(&self.status)
    }

    fn validate(&self) -> Result<()> {
        if self.format != 1
            || self.fidelity != "metadata"
            || self.path.is_empty()
            || self.path.len() > 24
            || self.duration_ms.is_some_and(|ms| ms > 86_400_000)
            || !matches!(
                self.framework.as_str(),
                "python"
                    | "langchain"
                    | "langgraph"
                    | "deepagents"
                    | "google-adk"
                    | "crewai"
                    | "opentelemetry"
                    | "typescript"
                    | "go"
                    | "jvm"
            )
            || !matches!(
                self.kind.as_str(),
                "graph" | "agent" | "task" | "model" | "tool" | "provider" | "read"
            )
            || !self.valid_outcome()
        {
            return Err(invalid(
                "Invalid observation format or metadata classification",
            ));
        }
        match self.boundary.as_str() {
            "client_request" if self.kind == "provider" && self.attempt > 0 => {}
            "framework_hook" if self.kind != "provider" && self.attempt == 0 => {}
            "trace_import" if self.framework == "opentelemetry" && self.attempt == 0 => {}
            _ => {
                return Err(invalid(
                    "Observation boundary and attempt do not match its kind",
                ));
            }
        }
        let required = [&self.id, &self.run_id, &self.invocation_id];
        let optional = [
            &self.task_id,
            &self.checkpoint_id,
            &self.parent_id,
            &self.source,
            &self.session_id,
            &self.native_event_id,
            &self.requested_model,
            &self.observed_model,
        ];
        if required
            .into_iter()
            .chain(self.path.iter())
            .chain(optional.into_iter().flatten())
            .any(|field| {
                !label(field) || application_recorder(&self.framework) && credential_segment(field)
            })
            || self.id.contains('/')
            || self.run_id.contains('/')
            || self.parent_id.as_ref() == Some(&self.invocation_id)
        {
            return Err(invalid("Invalid observation identity or path"));
        }
        if [&self.request_digest, &self.messages_digest]
            .into_iter()
            .flatten()
            .any(|hash| {
                hash.len() != 64
                    || !hash
                        .bytes()
                        .all(|digit| digit.is_ascii_hexdigit() && !digit.is_ascii_uppercase())
            })
        {
            return Err(invalid("Invalid observation request digest"));
        }
        Ok(())
    }
}

pub(super) fn capture(store: &Store, input: Value) -> Result<Value> {
    // Serde also accepts positional arrays for structs. Require named fields
    // before decoding so malformed or null summaries cannot become unary calls.
    let events = input
        .get("events")
        .and_then(Value::as_array)
        .ok_or_else(|| invalid("Expected an observation batch object"))?;
    if events.is_empty() || events.len() > MAX_EVENTS_PER_BATCH {
        return Err(invalid(
            "Observation batch must contain between 1 and 128 events",
        ));
    }
    if events.iter().any(|event| {
        !event.is_object()
            || event
                .get("stream")
                .is_some_and(|stream| !stream.is_object())
    }) {
        return Err(invalid("Expected observation and stream metadata objects"));
    }
    let batch: Batch = serde_json::from_value(input)
        .map_err(|_| invalid("Only versioned observation metadata fields are accepted"))?;
    let mut accepted = 0;
    let mut duplicate = 0;
    let mut changed_runs = BTreeSet::new();
    let mut coverage = std::collections::BTreeMap::<String, [u64; 2]>::new();
    for event in batch.events {
        event.validate()?;
        let value = serde_json::to_value(&event)
            .map_err(|_| invalid("Observation could not be encoded"))?;
        if let Some(existing) = store.optional("observations", &event.id)? {
            if existing != value {
                return Err(Error::new(
                    "CONFLICT",
                    "Observation ID already names different metadata",
                ));
            }
            duplicate += 1;
        } else {
            store.put("observations", &value)?;
            let totals = coverage.entry(event.framework).or_default();
            totals[0] += 1;
            totals[1] += u64::from(event.status == "complete");
            changed_runs.insert(event.run_id);
            accepted += 1;
        }
    }
    if !changed_runs.is_empty() {
        store.db.execute_batch(
            "CREATE INDEX IF NOT EXISTS observation_run_order ON platform_objects(
                project,workflow,json_extract(value,'$.run_id'),id)
                WHERE resource='observations'",
        )?;
    }
    for run in &changed_runs {
        let projection = observed_graph(store, run)?;
        if store.optional("graphs", run)?.is_some() {
            store.replace("graphs", &projection)?;
        } else {
            store.put("graphs", &projection)?;
        }
    }
    Ok(json!({"accepted":accepted,"duplicate":duplicate,"graphs":changed_runs,"coverage":coverage}))
}

/// Native recorder invocations have one runtime, one logical hook and one parent.
/// Existing framework hooks can still pair with Python or TypeScript providers.
fn native_conflict(events: &[Value], has_attempts: bool) -> bool {
    let first = &events[0];
    let mut hook_seen = false;
    for event in events {
        if event["framework"] != first["framework"] || event["parent_id"] != first["parent_id"] {
            return true;
        }
        if event["boundary"] == "framework_hook" {
            if hook_seen || has_attempts && event["kind"] != "model" {
                return true;
            }
            hook_seen = true;
        }
    }
    false
}

fn observed_graph(store: &Store, run: &str) -> Result<Value> {
    let mut query = store.db.prepare(RUN_EVENTS)?;
    let rows = query.query_map(
        params![
            store.project,
            store.id,
            run,
            (MAX_EVENTS_PER_RUN + 1) as i64
        ],
        |row| row.get::<_, String>(0),
    )?;
    let mut grouped = std::collections::BTreeMap::<String, Vec<Value>>::new();
    for (count, row) in rows.enumerate() {
        if count == MAX_EVENTS_PER_RUN {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "Observation run exceeds metadata limit",
            ));
        }
        let event: Value = decode(&row?)?;
        grouped
            .entry(required_str(&event, "invocation_id")?.to_owned())
            .or_default()
            .push(event);
    }

    let mut nodes = Vec::new();
    let mut edges = BTreeSet::new();
    let mut missing_parents = BTreeSet::new();
    let mut disputed_native = BTreeSet::new();
    for (invocation, events) in &grouped {
        let paths = events
            .iter()
            .map(|event| event["path"].to_string())
            .collect::<BTreeSet<_>>();
        let parents = events
            .iter()
            .filter_map(|event| event["parent_id"].as_str())
            .collect::<BTreeSet<_>>();
        let mut attempts = std::collections::BTreeMap::<u64, Vec<&Value>>::new();
        for event in events {
            if event["boundary"] == "client_request" {
                let number = event["attempt"].as_u64().expect("validated attempt");
                attempts.entry(number).or_default().push(event);
            }
        }
        let imports = events
            .iter()
            .filter(|event| event["boundary"] == "trace_import")
            .count();
        let native = events.iter().any(|event| {
            event["framework"]
                .as_str()
                .is_some_and(application_recorder)
        });
        let ambiguous = native && native_conflict(events, !attempts.is_empty())
            || paths.len() > 1
            || parents.len() > 1
            || attempts.values().any(|observations| observations.len() > 1)
            || (imports > 0 && imports != events.len());
        if ambiguous {
            if native {
                disputed_native.insert(invocation.as_str());
            }
        } else {
            for parent in parents {
                if grouped.contains_key(parent) {
                    edges.insert((parent, invocation));
                } else {
                    missing_parents.insert(parent);
                }
            }
        }
        // A completion hook may already reflect middleware changes. When a start
        // exists, compare only the pre-call snapshot, even if its digest is absent.
        let hooks = events
            .iter()
            .filter(|event| event["kind"] == "model" && event["boundary"] == "framework_hook");
        let started = hooks.clone().any(|event| event["status"] == "attempted");
        let message_snapshots = hooks
            .filter(|event| !started || event["status"] == "attempted")
            .filter_map(|event| event["messages_digest"].as_str())
            .collect::<BTreeSet<_>>();
        let message_comparison = attempts.iter().filter_map(|(attempt, observed)| {
            if ambiguous || message_snapshots.len() != 1 {
                return None;
            }
            observed[0]["messages_digest"].as_str().map(|provider| {
                json!({"attempt":attempt,"changed":Some(provider) != message_snapshots.first().copied()})
            })
        }).collect::<Vec<_>>();
        let attempts = attempts.into_iter().map(|(number, observations)| {
            let mut row = json!({"attempt":number,"events":observations.iter().map(|event| &event["id"]).collect::<Vec<_>>()});
            // A disputed identity only supports a list of evidence IDs. Never
            // settle disagreement by choosing whichever record sorted first.
            if !ambiguous && let Some(stream) = observations[0].get("stream") {
                row["stream"] = stream.clone();
                row["status"] = observations[0]["status"].clone();
            }
            row
        }).collect::<Vec<_>>();
        nodes.push(json!({
            "id":invocation,"path":events[0]["path"],"attempts":attempts,
            "events":events.iter().map(|event| &event["id"]).collect::<Vec<_>>(),
            "message_comparison":message_comparison,
            "correlation":if ambiguous {"ambiguous"} else if events.len() > 1 {"explicit"} else {"single"},
            "replay_eligible":false,
        }));
    }
    let edges = edges
        .into_iter()
        // An unambiguous child must not point to a disputed parent or
        // accidentally attach to a different native recorder.
        .filter(|(from, to)| {
            if disputed_native.contains(from) {
                return false;
            }
            let parent = grouped[*from][0]["framework"].as_str().unwrap_or_default();
            let child = grouped[*to][0]["framework"].as_str().unwrap_or_default();
            if application_recorder(parent) || application_recorder(child) {
                parent == child
            } else {
                true
            }
        })
        .map(|(from, to)| json!({"from":from,"to":to}))
        .collect::<Vec<_>>();
    Ok(json!({
        "id":run,"run_id":run,"format":1,"nodes":nodes,"edges":edges,"missing_parents":missing_parents,
        "declared":store.workflow["discovery"],"fidelity":"metadata","replay_eligible":false,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn metadata(id: &str, run_id: &str, invocation_id: &str) -> Value {
        json!({
            "format":1,"id":id,"run_id":run_id,"invocation_id":invocation_id,"attempt":0,
            "framework":"langchain","kind":"agent","boundary":"framework_hook","fidelity":"metadata",
            "path":["analysis"],"status":"complete"
        })
    }

    #[tokio::test]
    async fn observed_graph_indexes_legacy_rows_only_when_the_projection_changes() {
        let directory = tempfile::tempdir().unwrap();
        let mut config = crate::Config::load(std::path::Path::new("config.yaml")).unwrap();
        config.database = directory.path().join("registry.sqlite3");
        config.platform.workflows.clear();
        config.seed_demo_invocation = false;
        let service = Service::open(config).unwrap();
        let mut db = Connection::open(&service.config.database).unwrap();
        // Begin with the platform table as it appeared before the index.
        db.execute_batch(
            "CREATE TABLE platform_objects (
                project TEXT NOT NULL, workflow TEXT NOT NULL, resource TEXT NOT NULL,
                id TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(project,workflow,resource,id));",
        )
        .unwrap();
        let tx = db.transaction().unwrap();
        for number in 0..256 {
            let id = format!("other-{number:03}");
            put(
                &tx,
                "studio",
                "research",
                "observations",
                &id,
                &metadata(&id, &id, "other"),
            )
            .unwrap();
        }
        for (project, workflow, id) in [
            ("studio", "research", "z-last"),
            ("studio", "research", "a-first"),
            ("other-project", "research", "wrong-project"),
            ("studio", "other-workflow", "wrong-workflow"),
        ] {
            put(
                &tx,
                project,
                workflow,
                "observations",
                id,
                &metadata(id, "chosen", "target"),
            )
            .unwrap();
        }
        let other_resource = json!({"id":"separate","run_id":"chosen","invocation_id":"target"});
        put(
            &tx,
            "studio",
            "research",
            "graphs",
            "separate",
            &other_resource,
        )
        .unwrap();
        put(
            &tx,
            "studio",
            "",
            "workflows",
            "research",
            &json!({"id":"research","discovery":{}}),
        )
        .unwrap();
        let legacy = json!({"id":"chosen","nodes":[{"id":"target","events":["a-first","z-last"]}]});
        put(&tx, "studio", "research", "graphs", "chosen", &legacy).unwrap();
        tx.commit().unwrap();

        let index_exists = || {
            db.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='index' AND name='observation_run_order')",
            [],
            |row| row.get::<_, bool>(0),
        ).unwrap()
        };
        let graph_path = "workflows/research/graphs/chosen";
        let observations_path = "workflows/research/observations";
        let before = dispatch(
            service.clone(),
            "GET",
            graph_path,
            Value::Null,
            "reader",
            "",
            false,
        )
        .await
        .unwrap();
        assert_eq!(before, legacy);
        assert!(!index_exists());

        let duplicate = dispatch(
            service.clone(),
            "POST",
            observations_path,
            json!({"events":[metadata("a-first", "chosen", "target")]}),
            "collector",
            "duplicate-legacy",
            false,
        )
        .await
        .unwrap();
        assert_eq!(duplicate["duplicate"], 1);
        assert!(!index_exists());

        let changed = dispatch(
            service.clone(),
            "POST",
            observations_path,
            json!({"events":[metadata("m-new", "chosen", "target")]}),
            "collector",
            "update-legacy",
            false,
        )
        .await
        .unwrap();
        assert_eq!(changed["accepted"], 1);
        assert!(index_exists());

        let plan = db
            .prepare(&format!("EXPLAIN QUERY PLAN {RUN_EVENTS}"))
            .unwrap()
            .query_map(
                params![
                    "studio",
                    "research",
                    "chosen",
                    MAX_EVENTS_PER_RUN as i64 + 1
                ],
                |row| row.get::<_, String>(3),
            )
            .unwrap()
            .collect::<rusqlite::Result<Vec<_>>>()
            .unwrap();
        assert!(
            plan.iter().any(|step| step.contains("SEARCH")
                && step.contains("observation_run_order")
                && step.contains("<expr>=?")),
            "{plan:?}"
        );
        assert!(
            plan.iter().all(|step| !step.contains("TEMP B-TREE")),
            "{plan:?}"
        );

        let graph = dispatch(service, "GET", graph_path, Value::Null, "reader", "", false)
            .await
            .unwrap();
        assert_eq!(graph["nodes"].as_array().unwrap().len(), 1);
        assert_eq!(
            graph["nodes"][0]["events"],
            json!(["a-first", "m-new", "z-last"])
        );
    }

    #[tokio::test]
    async fn a_full_batch_may_touch_a_different_run_per_event() {
        // Deliveries batch by arrival order, so concurrent runs share a batch and
        // a rejected batch is dropped. Bound events per batch, never runs.
        let temporary = tempfile::tempdir().unwrap();
        let mut config = crate::Config::load(std::path::Path::new("config.yaml")).unwrap();
        config.database = temporary.path().join("spread.sqlite3");
        let service = Service::open(config).unwrap();
        let batch = |count: usize| {
            let events = (0..count)
                .map(|i| metadata(&format!("event-{i}"), &format!("run-{i}"), "target"))
                .collect::<Vec<_>>();
            json!({"events":events})
        };
        let send = |count, key| {
            let path = "workflows/research/observations";
            dispatch(
                service.clone(),
                "POST",
                path,
                batch(count),
                "collector",
                key,
                false,
            )
        };
        let error = send(MAX_EVENTS_PER_BATCH + 1, "oversized")
            .await
            .unwrap_err();
        assert_eq!(error.code, "INVALID_INPUT");
        let reply = send(MAX_EVENTS_PER_BATCH, "spread").await.unwrap();
        assert_eq!(reply["accepted"], MAX_EVENTS_PER_BATCH);
        assert_eq!(
            reply["graphs"].as_array().unwrap().len(),
            MAX_EVENTS_PER_BATCH
        );
    }
}
