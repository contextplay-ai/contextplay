//! Protocol 1.0 metadata log. A batch, its per-run offsets, projection and receipt
//! share one transaction. Historical views are recomputed from immutable records.
mod assemble;
mod cursor;
mod history;

use super::*;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

const MAX_EVENTS: usize = 4096;
const MAX_BATCH: usize = 128;
const MAX_RUN_BYTES: usize = 8 * 1024 * 1024;
const HEADS: &str = "trace_heads";
const EVENTS: &str = "trace_events";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Batch {
    events: Vec<Event>,
    producer: Option<String>,
    event_time_ms: Option<u64>,
    workflow_version: Option<String>,
    binding: Option<String>,
}

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Event {
    protocol: String,
    id: String,
    run: String,
    invocation: String,
    attempt: u32,
    seq: u32,
    parents: Vec<String>,
    kind: String,
    boundary: String,
    fidelity: String,
    policy: String,
    // A required JSON null or reference. Never dereference an object supplied by a producer.
    artifact: Value,
}

fn valid_label(id: &str) -> bool {
    (1..=128).contains(&id.len())
        && id.as_bytes()[0].is_ascii_alphanumeric()
        && id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._/-".contains(&c))
        && !id.starts_with("sk-")
        && !id.starts_with("AIza")
}

impl Event {
    fn validate(&self) -> Result<()> {
        if self.protocol != "1.0"
            || !valid_label(&self.id)
            || !valid_label(&self.run)
            || !valid_label(&self.invocation)
            || !(1..=1_000_000_000).contains(&self.attempt)
            || !(1..=1_000_000_000).contains(&self.seq)
            || self.parents.len() > 128
            || self
                .parents
                .iter()
                .any(|p| !valid_label(p) || p == &self.invocation)
            || self.parents.iter().collect::<BTreeSet<_>>().len() != self.parents.len()
            || !matches!(
                self.kind.as_str(),
                "request" | "part" | "complete" | "failed" | "cancelled"
            )
            || !matches!(self.boundary.as_str(), "framework" | "client" | "transport")
            || !matches!(
                self.fidelity.as_str(),
                "complete" | "transformed" | "incomplete" | "opaque"
            )
            || self.policy.len() != 64
            || !self
                .policy
                .bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
            || !(self.artifact.is_null() || self.artifact.as_str().is_some_and(valid_label))
        {
            return Err(invalid("Invalid protocol 1.0 event metadata"));
        }
        Ok(())
    }

    fn terminal(&self) -> bool {
        matches!(self.kind.as_str(), "complete" | "failed" | "cancelled")
    }
}

#[derive(Serialize, Deserialize)]
struct Record {
    event: Event,
    producer: String,
    event_time_ms: Option<u64>,
    workflow_version: Option<String>,
    binding: Option<String>,
    accepted_at: u64,
    offset: usize,
    revision: u64,
    late_until: Option<u64>,
}

#[derive(Serialize, Deserialize)]
struct Head {
    id: String,
    revision: u64,
    count: usize,
    bytes: usize,
    cursor_key: [u8; 32],
    index_offset: u64,
}

fn log(
    db: &Connection,
    project: &str,
    workflow: &str,
    run: &str,
    revision: u64,
) -> Result<Vec<Record>> {
    let mut stmt = db.prepare(
        "SELECT value FROM platform_objects WHERE project=?1 AND workflow=?2
        AND resource='trace_events' AND json_extract(value,'$.event.run')=?3
        AND json_extract(value,'$.revision')<=?4 ORDER BY json_extract(value,'$.offset')",
    )?;
    stmt.query_map(params![project, workflow, run, revision as i64], |r| {
        r.get::<_, String>(0)
    })?
    .map(|row| decode(&row?))
    .collect()
}

fn conflict() -> Error {
    Error::new(
        "EVENT_CONFLICT",
        "Inconsistent event identity, sequence or causal links",
    )
}

pub(super) fn capture(store: &Store, input: Value) -> Result<Value> {
    let batch: Batch = serde_json::from_value(input)
        .map_err(|_| invalid("Expected a batch of protocol 1.0 metadata envelopes"))?;
    if batch.binding.as_deref().is_some_and(|v| !valid_label(v)) {
        return Err(invalid("Invalid trace binding"));
    }
    if let Some(version) = &batch.workflow_version {
        store.get("versions", identifier(version)?)?;
    }
    if !(1..=MAX_BATCH).contains(&batch.events.len())
        || batch.producer.as_deref().is_some_and(|p| !valid_label(p))
        || batch
            .event_time_ms
            .is_some_and(|ms| ms > 253_402_300_799_999)
    {
        return Err(invalid(
            "Expected 1 to 128 events with valid producer metadata",
        ));
    }
    let producer = batch.producer.unwrap_or_else(|| digest(&store.actor));
    let at = now();
    let mut accepted = Vec::new();
    let mut duplicates = Vec::new();
    let mut heads = BTreeMap::<String, Head>::new();
    for event in batch.events {
        event.validate()?;
        if let Some(raw) = store.optional(EVENTS, &event.id)? {
            let stored: Record = decode(&raw.to_string())?;
            if stored.event != event
                || stored.producer != producer
                || stored.event_time_ms != batch.event_time_ms
                || stored.workflow_version != batch.workflow_version
                || stored.binding != batch.binding
            {
                return Err(conflict());
            }
            duplicates.push(event.id);
            continue;
        }
        let run = &event.run;
        if !heads.contains_key(run) {
            let mut head = match store.optional(HEADS, run)? {
                Some(raw) => decode::<Head>(&raw.to_string())?,
                None => Head {
                    id: run.clone(),
                    revision: 0,
                    count: 0,
                    bytes: 0,
                    cursor_key: cursor::key()?,
                    index_offset: 0,
                },
            };
            head.revision += 1;
            heads.insert(run.clone(), head);
        }
        let head = heads.get_mut(run).expect("head initialized");
        head.count += 1;
        let late_until = event
            .terminal()
            .then(|| at.saturating_add(store.service.config.platform.trace_grace_seconds));
        let entry = Record {
            event,
            producer: producer.clone(),
            event_time_ms: batch.event_time_ms,
            binding: batch.binding.clone(),
            workflow_version: batch.workflow_version.clone(),
            accepted_at: at,
            revision: head.revision,
            offset: head.count,
            late_until,
        };
        let value = json!(entry);
        head.bytes += value.to_string().len();
        if head.count > MAX_EVENTS || head.bytes > MAX_RUN_BYTES {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "Trace exceeds the per-run event or byte ceiling",
            ));
        }
        put(
            store.db,
            store.project,
            store.id,
            EVENTS,
            &entry.event.id,
            &value,
        )?;
        accepted.push(entry.event.id);
    }
    // Bound amplification when a small upload touches many large runs.
    if heads.values().map(|h| h.bytes).sum::<usize>() > 2 * MAX_RUN_BYTES {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Split the batch across fewer runs",
        ));
    }
    let mut revisions = BTreeMap::new();
    for (run, mut head) in heads {
        let records = log(store.db, store.project, store.id, &run, head.revision)?;
        let projection = assemble::project(&run, head.revision, &records)?;
        history::index(store, &mut head, &projection, at)?;
        if head.revision == 1 {
            store.put(HEADS, &json!(head))?;
            store.put("trace_views", &projection)?;
        } else {
            store.replace(HEADS, &json!(head))?;
            store.replace("trace_views", &projection)?;
        }
        revisions.insert(run, head.revision);
    }
    Ok(
        json!({"accepted":accepted.len(),"duplicate":duplicates.len(),"accepted_ids":accepted,
        "duplicate_ids":duplicates,"revisions":revisions}),
    )
}

pub(super) fn read_trace(
    db: &Connection,
    project: &str,
    workflow: &str,
    resource: &str,
    query: &Value,
) -> Result<Value> {
    if resource == "traces" && query["run"].is_null() {
        return history::search(db, project, workflow, query);
    }
    if history::FILTERS.iter().any(|name| !query[*name].is_null()) {
        return Err(invalid("Use filters on the trace collection"));
    }
    let run = required_str(query, "run")?;
    if !valid_label(run) {
        return Err(invalid("Invalid run identity"));
    }
    let head: Head = decode(&get(db, project, workflow, HEADS, run)?.to_string())?;
    let explicit = query["revision"].as_u64();
    let mut revision = explicit.unwrap_or(head.revision);
    if !(1..=head.revision).contains(&revision) {
        return Err(missing());
    }
    if resource == "traces" {
        if !query["cursor"].is_null() || !query["limit"].is_null() {
            return Err(invalid("Use fragments for paging"));
        }
        if explicit.is_none() {
            return get(db, project, workflow, "trace_views", run);
        }
        return assemble::project(run, revision, &log(db, project, workflow, run, revision)?);
    }
    let limit = query["limit"].as_u64().unwrap_or(25);
    if !(1..=100).contains(&limit) {
        return Err(invalid("Choose a limit from 1 to 100"));
    }
    let after = if let Some(token) = query["cursor"].as_str() {
        let (water, offset) = cursor::open(&head.cursor_key, token, b"fragments")?;
        if water > head.revision || explicit.is_some_and(|n| n != water) {
            return Err(invalid("Mismatched cursor revision"));
        }
        revision = water;
        offset
    } else {
        0
    };
    let mut stmt = db.prepare(
        "SELECT value FROM platform_objects WHERE project=?1 AND workflow=?2
        AND resource='trace_events' AND json_extract(value,'$.event.run')=?3
        AND json_extract(value,'$.offset')>?4 AND json_extract(value,'$.revision')<=?5
        ORDER BY json_extract(value,'$.offset') LIMIT ?6",
    )?;
    let mut items = stmt
        .query_map(
            params![
                project,
                workflow,
                run,
                after as i64,
                revision as i64,
                (limit + 1) as i64
            ],
            |r| r.get::<_, String>(0),
        )?
        .map(|row| decode::<Record>(&row?))
        .collect::<Result<Vec<_>>>()?;
    let next = if items.len() > limit as usize {
        items.pop();
        Some(cursor::seal(
            &head.cursor_key,
            revision,
            after + limit,
            b"fragments",
        )?)
    } else {
        None
    };
    // The metadata viewer has no authority over object references.
    for row in &mut items {
        row.event.artifact = Value::Null;
    }
    Ok(json!({"items":items,"revision":revision,"next_cursor":next}))
}
