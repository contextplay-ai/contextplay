//! Collect one expressly identified detached, unreferenced revision.

use super::*;
use std::collections::BTreeMap;

const MAX_EXACT_SECONDS: u64 = (1 << 53) - 1;
const MARKS: &str = "revision_marks";
const ORIGINS: &str = "revision_origins";
const TOMBSTONES: &str = "revision_tombstones";
const SCAN: &str = "contextplay-revision-scan-v1";
const COLLECT: &str = "contextplay-revision-collect-v1";

fn in_use() -> Error {
    Error::new(
        "REVISION_IN_USE",
        "Revision is referenced or cannot be proven eligible",
    )
}

fn stale() -> Error {
    Error::new("STALE_PLAN", "Use a fresh revision scan")
}

// Stored timestamps are truncated to whole seconds. Add one second so
// eligibility can never begin before the complete configured interval elapses.
fn after_interval(start: u64, seconds: u64) -> Option<u64> {
    start
        .checked_add(seconds)?
        .checked_add(1)
        .filter(|end| *end <= MAX_EXACT_SECONDS)
}

fn timestamp(document: &Value, field: &str) -> Option<u64> {
    document[field]
        .as_u64()
        .filter(|value| *value <= MAX_EXACT_SECONDS)
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}

fn digest_field<'a>(value: &'a Value, field: &str) -> Result<&'a str> {
    required_str(value, field).and_then(|id| {
        if valid_digest(id) {
            Ok(id)
        } else {
            Err(invalid(format!(
                "{field} must be a lowercase SHA-256 digest"
            )))
        }
    })
}

fn references(value: &Value, version: &str) -> bool {
    match value {
        Value::String(text) => text.contains(version),
        Value::Array(items) => items.iter().any(|item| references(item, version)),
        Value::Object(fields) => fields
            .iter()
            .any(|(key, item)| key.contains(version) || references(item, version)),
        _ => false,
    }
}

fn known_resource(resource: &str) -> bool {
    RESOURCES.contains(&resource)
        || matches!(
            resource,
            "binding-directory"
                | "component_states"
                | "erasure_plans"
                | "holdout_usage"
                | "platform_pins"
                | "platform_samples"
                | "platform_observed_pins"
                | "trace_events"
                | "trace_heads"
                | "trace_index"
                | "trace_views"
                | "trace_watermark"
                | "revision_marks"
                | "revision_origins"
                | "revision_tombstones"
        )
}

struct Budget(usize);

impl Budget {
    fn charge(&mut self, bytes: usize) -> Result<()> {
        self.0 = self.0.checked_sub(bytes).ok_or_else(|| {
            Error::new(
                "BUDGET_EXCEEDED",
                "Revision scan exceeds its configured byte limit",
            )
        })?;
        Ok(())
    }

    fn row(&mut self, row: &rusqlite::Row<'_>) -> Result<()> {
        self.charge(usize::try_from(row.get::<_, i64>(0)?).map_err(|_| in_use())?)
    }
}

fn stored(raw: &str) -> Result<Value> {
    contextplay_plan::render::decode_unique(raw.as_bytes()).map_err(|_| in_use())
}

fn receipt_hashes(value: &Value) -> Result<Vec<&str>> {
    let hashes = value
        .as_array()
        .ok_or_else(in_use)?
        .iter()
        .map(|item| {
            item.as_str()
                .filter(|text| valid_digest(text))
                .ok_or_else(in_use)
        })
        .collect::<Result<Vec<_>>>()?;
    if hashes.windows(2).any(|pair| pair[0] >= pair[1]) {
        return Err(in_use());
    }
    Ok(hashes)
}

fn control_receipt(operation: Option<&str>, document: &Value) -> Result<bool> {
    let allowed: &[&str] = match operation {
        Some("revision-scan") if document["format"] == SCAN => {
            &["format", "id", "version", "fingerprint", "eligible_at"]
        }
        Some("revision-collect") if document["format"] == COLLECT => &[
            "format",
            "id",
            "version",
            "retired_receipts",
            "collected_at",
        ],
        Some("revision-scan" | "revision-collect") => return Err(in_use()),
        _ => return Ok(false),
    };
    let fields = document.as_object().ok_or_else(in_use)?;
    if fields.len() != allowed.len() || allowed.iter().any(|key| !fields.contains_key(*key)) {
        return Err(in_use());
    }
    digest_field(document, "id").map_err(|_| in_use())?;
    digest_field(document, "version").map_err(|_| in_use())?;
    if operation == Some("revision-scan") {
        digest_field(document, "fingerprint").map_err(|_| in_use())?;
        if timestamp(document, "eligible_at").is_none() {
            return Err(in_use());
        }
    } else if document["id"] != document["version"]
        || !document["retired_receipts"].is_u64()
        || timestamp(document, "collected_at").is_none()
    {
        return Err(in_use());
    }
    Ok(true)
}

struct Receipt {
    actor: String,
    key: String,
    hash: String,
}

struct Snapshot {
    fingerprint: String,
    oldest_eligibility: u64,
    receipts: Vec<Receipt>,
    grace: u64,
}

struct VersionNode {
    content_id: String,
    parent: Option<String>,
    merge_parent: Option<String>,
}

struct MergeEdge {
    base: String,
    source: String,
    target: String,
}

impl VersionNode {
    fn read(document: &Value, id: &str, default: &str, workflow_digest: &Value) -> Result<Self> {
        let parent = match document.get("parent_version") {
            Some(Value::Null) if id == default => None,
            Some(Value::String(parent)) if id != default && valid_digest(parent) => {
                Some(parent.clone())
            }
            _ => return Err(in_use()),
        };
        let merge_parent = match document.get("merge_parent") {
            None => None,
            Some(Value::String(parent)) if id != default && valid_digest(parent) => {
                Some(parent.clone())
            }
            _ => return Err(in_use()),
        };
        if !valid_digest(id)
            || !document["context"].is_object()
            || document["workflow_digest"] != *workflow_digest
            || timestamp(document, "created_at").is_none()
        {
            return Err(in_use());
        }
        Ok(Self {
            content_id: version_id(workflow_digest, &document["context"], parent.as_deref()),
            parent,
            merge_parent,
        })
    }
}

fn verify_lineage(
    default: &str,
    versions: &BTreeMap<String, VersionNode>,
    merges: &BTreeMap<String, MergeEdge>,
    heads: &[String],
) -> Result<()> {
    if !versions.contains_key(default)
        || heads.iter().any(|head| !versions.contains_key(head))
        || merges.keys().any(|id| !versions.contains_key(id))
    {
        return Err(in_use());
    }
    let mut children = BTreeMap::<&str, Vec<&str>>::new();
    let mut remaining = BTreeMap::<&str, usize>::new();
    for (id, node) in versions {
        match (node.merge_parent.as_deref(), merges.get(id)) {
            (None, None) if node.content_id == *id => {}
            (Some(source), Some(edge))
                if edge.source == source
                    && node.parent.as_deref() == Some(edge.target.as_str())
                    && versions.contains_key(&edge.base)
                    && digest(&json!({"kind":"merge","version":node.content_id,
                    "source":edge.source,"base":edge.base}))
                        == *id => {}
            _ => return Err(in_use()),
        }
        let mut count = 0;
        for parent in [&node.parent, &node.merge_parent].into_iter().flatten() {
            if !versions.contains_key(parent) {
                return Err(in_use());
            }
            children.entry(parent.as_str()).or_default().push(id);
            count += 1;
        }
        remaining.insert(id, count);
    }
    // Every version must be reachable from the sole root through acyclic parent edges.
    let mut work = vec![default];
    let mut visited = 0;
    while let Some(id) = work.pop() {
        visited += 1;
        for child in children.remove(id).unwrap_or_default() {
            let count = remaining.get_mut(child).ok_or_else(in_use)?;
            *count -= 1;
            if *count == 0 {
                work.push(child);
            }
        }
    }
    if visited != versions.len() {
        return Err(in_use());
    }
    Ok(())
}

fn load_objects(store: &Store, version: &str, budget: &mut Budget) -> Result<(Value, Value)> {
    let default = digest_field(&store.workflow, "default_version").map_err(|_| in_use())?;
    let workflow_digest = &store.workflow["discovery"]["workflow_digest"];
    if references(&store.workflow, version) {
        return Err(in_use());
    }
    let mut query = store.db.prepare(
        "SELECT length(CAST(resource AS BLOB))+length(CAST(id AS BLOB))+length(CAST(value AS BLOB)),
                resource,id,value FROM platform_objects WHERE project=?1 AND workflow=?2",
    )?;
    let mut rows = query.query(params![store.project, store.id])?;
    let mut candidate = None;
    let mut origin = None;
    let mut lineage = BTreeMap::new();
    let mut merges = BTreeMap::new();
    let mut heads = Vec::new();
    while let Some(row) = rows.next()? {
        budget.row(row)?;
        let resource: String = row.get(1)?;
        let id: String = row.get(2)?;
        let raw: String = row.get(3)?;
        let document = stored(&raw)?;
        let record_id = if resource == "trace_events" {
            &document["event"]["id"]
        } else {
            &document["id"]
        };
        if !known_resource(&resource) || *record_id != id {
            return Err(in_use());
        }
        match resource.as_str() {
            "versions" => {
                let node = VersionNode::read(&document, &id, default, workflow_digest)?;
                if id == version {
                    if node.merge_parent.is_some() || node.parent.is_none() {
                        return Err(in_use());
                    }
                    candidate = Some(document.clone());
                }
                lineage.insert(id.clone(), node);
            }
            "merges" => {
                let field = |key| {
                    digest_field(&document, key)
                        .map(str::to_owned)
                        .map_err(|_| in_use())
                };
                merges.insert(
                    id.clone(),
                    MergeEdge {
                        base: field("base")?,
                        source: field("source")?,
                        target: field("target")?,
                    },
                );
            }
            "branches" => {
                if document["generation"]
                    .as_u64()
                    .is_none_or(|value| value == 0)
                {
                    return Err(in_use());
                }
                heads.push(
                    digest_field(&document, "version")
                        .map_err(|_| in_use())?
                        .to_owned(),
                );
            }
            _ => {}
        }
        match resource.as_str() {
            ORIGINS => {
                if !valid_digest(&id)
                    || digest_field(&document, "document_digest").is_err()
                    || receipt_hashes(&document["receipts"])?.is_empty()
                {
                    return Err(in_use());
                }
                if id == version {
                    origin = Some(document);
                } else if references(&document, version) {
                    return Err(in_use());
                }
            }
            MARKS => {
                // Private plan records are checked on use. They do not own revisions.
                if document["format"] != SCAN
                    || !valid_digest(&id)
                    || digest_field(&document, "version").is_err()
                    || digest_field(&document, "fingerprint").is_err()
                    || timestamp(&document, "eligible_at").is_none()
                    || timestamp(&document, "observed_at").is_none()
                    || !document["actor"].is_string()
                {
                    return Err(in_use());
                }
            }
            TOMBSTONES => {
                if !control_receipt(Some("revision-collect"), &document)? || id == version {
                    return Err(in_use());
                }
            }
            "versions" if id == version => {}
            _ if id == version || references(&document, version) => return Err(in_use()),
            _ => {}
        }
    }
    verify_lineage(default, &lineage, &merges, &heads)?;
    Ok((candidate.ok_or_else(in_use)?, origin.ok_or_else(in_use)?))
}

fn load_receipts(
    store: &Store,
    version: &str,
    candidate: &Value,
    budget: &mut Budget,
) -> Result<Vec<Receipt>> {
    let mut query = store.db.prepare(
        "SELECT length(CAST(actor AS BLOB))+length(CAST(key AS BLOB))+length(CAST(fingerprint AS BLOB))
          +length(CAST(response AS BLOB))+coalesce(length(CAST(workflow AS BLOB)),0)
          +coalesce(length(CAST(operation AS BLOB)),0), actor,key,response,workflow,operation,fingerprint
         FROM platform_receipts WHERE project=?1 AND (workflow=?2 OR workflow IS NULL OR workflow='')",
    )?;
    let mut rows = query.query(params![store.project, store.id])?;
    let mut receipts = Vec::new();
    while let Some(row) = rows.next()? {
        budget.row(row)?;
        let document = stored(&row.get::<_, String>(3)?)?;
        if document.is_null() {
            continue;
        }
        let workflow: Option<String> = row.get(4)?;
        if workflow.as_deref() != Some(store.id)
            || !document.is_object()
            || !valid_digest(&row.get::<_, String>(6)?)
        {
            return Err(in_use());
        }
        let operation: Option<String> = row.get(5)?;
        if control_receipt(operation.as_deref(), &document)? {
            continue;
        }
        if references(&document, version) {
            if operation.as_deref() != Some("versions") || document != *candidate {
                return Err(in_use());
            }
            let actor: String = row.get(1)?;
            let key: String = row.get(2)?;
            let hash = digest(&json!([actor, key, document]));
            receipts.push(Receipt { actor, key, hash });
        }
    }
    receipts.sort_unstable_by(|left, right| left.hash.cmp(&right.hash));
    Ok(receipts)
}

fn snapshot(store: &Store, input: &Value, version: &str) -> Result<Snapshot> {
    let policy = store
        .service
        .config
        .platform
        .revision_retention
        .as_ref()
        .filter(|policy| policy.workflows.contains(store.id))
        .ok_or_else(|| {
            Error::new(
                "POLICY_DENIED",
                "Revision collection is disabled for this workflow",
            )
        })?;
    if policy.holds.contains(version) {
        return Err(in_use());
    }
    let mut budget = Budget(policy.max_scan_bytes);
    let external = input.get("__team_retention");
    let team_policy = if store.team {
        let external = external
            .filter(|data| data.as_object().is_some_and(|map| map.len() == 3))
            .ok_or_else(in_use)?;
        let bytes = external["bytes"]
            .as_u64()
            .and_then(|bytes| usize::try_from(bytes).ok())
            .ok_or_else(in_use)?;
        budget.charge(bytes)?;
        Some(digest_field(external, "policy").map_err(|_| in_use())?)
    } else if external.is_some() {
        return Err(invalid("Unexpected revision retention metadata"));
    } else {
        None
    };
    budget.charge(store.workflow.to_string().len())?;
    let (candidate, origin) = load_objects(store, version, &mut budget)?;
    let receipts = load_receipts(store, version, &candidate, &mut budget)?;
    let hashes: Vec<_> = receipts
        .iter()
        .map(|receipt| receipt.hash.as_str())
        .collect();
    let document_digest = digest(&candidate);
    if hashes.is_empty()
        || receipt_hashes(&origin["receipts"])? != hashes
        || origin["document_digest"] != document_digest
        || external
            .map(|data| receipt_hashes(&data["receipts"]))
            .transpose()?
            .is_some_and(|expected| expected != hashes)
    {
        return Err(in_use());
    }
    let fingerprint = digest(&json!([
        SCAN,
        store.project,
        store.id,
        store.actor,
        version,
        document_digest,
        hashes,
        team_policy,
        &policy.workflows,
        &policy.holds,
        policy.minimum_age_seconds,
        policy.grace_seconds,
        policy.max_scan_bytes
    ]));
    Ok(Snapshot {
        fingerprint,
        oldest_eligibility: after_interval(
            timestamp(&candidate, "created_at").ok_or_else(in_use)?,
            policy.minimum_age_seconds,
        )
        .ok_or_else(in_use)?,
        receipts,
        grace: policy.grace_seconds,
    })
}

fn check_fields(input: &Value, expected: &[&str]) -> Result<()> {
    if input.as_object().is_none_or(|map| {
        map.keys()
            .any(|key| key != "__team_retention" && !expected.contains(&key.as_str()))
    }) {
        return Err(invalid("Unexpected revision collection field"));
    }
    Ok(())
}

fn scan_deadline(snapshot: &Snapshot, observed_at: u64) -> Result<u64> {
    Ok(snapshot
        .oldest_eligibility
        .max(after_interval(observed_at, snapshot.grace).ok_or_else(stale)?))
}

fn seal_mark(snapshot: &Snapshot, observed_at: u64, deadline: u64) -> String {
    digest(&json!([SCAN, snapshot.fingerprint, observed_at, deadline]))
}

fn verify_mark(
    mark: &Value,
    store: &Store,
    version: &str,
    snapshot: &Snapshot,
    current: u64,
) -> Result<u64> {
    let observed_at = timestamp(mark, "observed_at").ok_or_else(stale)?;
    let deadline = scan_deadline(snapshot, observed_at)?;
    if mark["format"] != SCAN
        || mark["version"] != version
        || mark["actor"] != store.actor
        || mark["fingerprint"] != seal_mark(snapshot, observed_at, deadline)
        || observed_at > current
        || mark["eligible_at"] != deadline
    {
        return Err(stale());
    }
    Ok(deadline)
}

/// Record the first matching eligibility observation without disclosing revision contents.
pub(super) fn scan(store: &Store, input: Value) -> Result<Value> {
    check_fields(&input, &["version"])?;
    let version = digest_field(&input, "version")?;
    let snapshot = snapshot(store, &input, version)?;
    let id = digest(&json!([SCAN, snapshot.fingerprint]));
    let current = now();
    let mark = if let Some(previous) = store.optional(MARKS, &id)? {
        previous
    } else {
        let deadline = scan_deadline(&snapshot, current)?;
        let mark = json!({"format":SCAN,"id":id,"version":version,"actor":store.actor,
            "fingerprint":seal_mark(&snapshot, current, deadline),"observed_at":current,"eligible_at":deadline});
        store.put(MARKS, &mark)?;
        mark
    };
    let deadline = verify_mark(&mark, store, version, &snapshot, current)?;
    Ok(
        json!({"format":SCAN,"id":id,"version":version,"fingerprint":mark["fingerprint"],
        "eligible_at":deadline}),
    )
}

/// Recheck the sealed scan and retire exactly one revision in the caller's write transaction.
pub(super) fn collect(store: &Store, input: Value) -> Result<Value> {
    collect_at(store, input, now)
}

fn collect_at(store: &Store, input: Value, clock: impl FnOnce() -> u64) -> Result<Value> {
    check_fields(&input, &["version", "plan", "expected_digest"])?;
    let version = digest_field(&input, "version")?;
    let plan = digest_field(&input, "plan")?;
    let expected = digest_field(&input, "expected_digest")?;
    let snapshot = snapshot(store, &input, version)?;
    if digest(&json!([SCAN, snapshot.fingerprint])) != plan {
        return Err(stale());
    }
    let mark = store.optional(MARKS, plan)?.ok_or_else(stale)?;
    let collected_at = clock();
    if collected_at > MAX_EXACT_SECONDS || mark["fingerprint"] != expected {
        return Err(stale());
    }
    if collected_at < verify_mark(&mark, store, version, &snapshot, collected_at)? {
        return Err(Error::new(
            "RETENTION_PENDING",
            "Revision collection grace has not elapsed",
        ));
    }
    let retired_receipts = snapshot.receipts.len();
    for receipt in snapshot.receipts {
        if store.db.execute(
            "UPDATE platform_receipts SET response='null'
             WHERE project=?1 AND workflow=?2 AND operation='versions' AND actor=?3 AND key=?4",
            params![store.project, store.id, receipt.actor, receipt.key],
        )? != 1
        {
            return Err(stale());
        }
    }
    if store.db.execute(
        "DELETE FROM platform_objects WHERE project=?1 AND workflow=?2
         AND resource IN ('versions','revision_origins') AND id=?3",
        params![store.project, store.id, version],
    )? != 2
    {
        return Err(stale());
    }
    let tombstone = json!({"format":COLLECT,"id":version,"version":version,"retired_receipts":retired_receipts,"collected_at":collected_at});
    store.put(TOMBSTONES, &tombstone)?;
    Ok(tombstone)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deadlines_round_up_and_stay_within_exact_json_integer_range() {
        assert_eq!(after_interval(10, 1), Some(12));
        assert_eq!(
            after_interval(MAX_EXACT_SECONDS - 2, 1),
            Some(MAX_EXACT_SECONDS)
        );
        assert_eq!(after_interval(MAX_EXACT_SECONDS - 1, 1), None);
        assert_eq!(after_interval(u64::MAX, 1), None);
    }

    #[tokio::test]
    async fn collection_rechecks_references_and_retires_only_the_creation_receipt() {
        let directory = tempfile::tempdir().unwrap();
        let mut config = crate::Config::load(std::path::Path::new("config.yaml")).unwrap();
        config.database = directory.path().join("registry.sqlite3");
        config.seed_demo_invocation = false;
        config.platform.revision_retention = Some(crate::core::RevisionRetention {
            workflows: ["research".to_owned()].into_iter().collect(),
            holds: Default::default(),
            minimum_age_seconds: 1,
            grace_seconds: 600,
            max_scan_bytes: 100_000,
        });
        let service = Service::open(config).unwrap();
        let mut db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE platform_objects(project TEXT,workflow TEXT,resource TEXT,id TEXT,value TEXT,
                                           PRIMARY KEY(project,workflow,resource,id));
             CREATE TABLE platform_receipts(project TEXT,actor TEXT,key TEXT,fingerprint TEXT,response TEXT,
                                            workflow TEXT,operation TEXT,PRIMARY KEY(project,actor,key));",
        ).unwrap();
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let workflow_digest = json!("fixture");
        let default = version_id(&workflow_digest, &json!({}), None);
        let store = Store {
            db: &tx,
            project: "studio",
            id: "research",
            service: &service,
            actor: "author",
            workflow: json!({"default_version":default, "discovery":{"workflow_digest":workflow_digest}}),
            team: false,
            started: Instant::now(),
        };
        let base = version_document(&store, &json!({}), None, store.actor);
        let mut version =
            version_document(&store, &json!({"probe":1}), Some(&default), store.actor);
        version["created_at"] = json!(now().saturating_sub(60));
        let id = version["id"].as_str().unwrap();
        store.put("versions", &base).unwrap();
        store.put("versions", &version).unwrap();
        store
            .put(
                ORIGINS,
                &json!({"id":id,"document_digest":digest(&version),
            "receipts":[digest(&json!([store.actor,"create",version]))]}),
            )
            .unwrap();
        for (key, value, operation) in [
            ("create", &version, "versions"),
            ("register", &store.workflow, "workflows"),
        ] {
            tx.execute(
                "INSERT INTO platform_receipts VALUES('studio','author',?1,?2,?3,'research',?4)",
                params![key, digest(&key), value.to_string(), operation],
            )
            .unwrap();
        }
        let mark = scan(&store, json!({"version":id})).unwrap();
        tx.execute(
            "INSERT INTO platform_receipts VALUES('studio','author','mark',?1,?2,'research','revision-scan')",
            params![digest(&"mark"), mark.to_string()],
        ).unwrap();
        let collect_request =
            json!({"version":id,"plan":mark["id"],"expected_digest":mark["fingerprint"]});
        store
            .put(
                "component_states",
                &json!({"id":"component","source":{"revision":id}}),
            )
            .unwrap();
        assert_eq!(
            collect(&store, collect_request.clone()).unwrap_err().code,
            "REVISION_IN_USE"
        );
        assert!(store.get("versions", id).is_ok());
        tx.execute(
            "DELETE FROM platform_objects WHERE resource='component_states'",
            [],
        )
        .unwrap();
        assert_eq!(
            collect(&store, collect_request.clone()).unwrap_err().code,
            "RETENTION_PENDING"
        );
        let mut elapsed_mark = store.get(MARKS, mark["id"].as_str().unwrap()).unwrap();
        let observed = elapsed_mark.clone();
        elapsed_mark["eligible_at"] = json!(now());
        store.replace(MARKS, &elapsed_mark).unwrap();
        assert_eq!(
            collect(&store, collect_request.clone()).unwrap_err().code,
            "STALE_PLAN"
        );
        store.replace(MARKS, &observed).unwrap();
        let response = collect_at(&store, collect_request, || {
            mark["eligible_at"].as_u64().unwrap()
        })
        .unwrap();
        assert_eq!(response["retired_receipts"], 1);
        assert!(store.optional("versions", id).unwrap().is_none());
        assert!(store.optional(ORIGINS, id).unwrap().is_none());
        assert_eq!(store.get(TOMBSTONES, id).unwrap(), response);
        let responses: Vec<String> = tx
            .prepare("SELECT response FROM platform_receipts ORDER BY key")
            .unwrap()
            .query_map([], |row| row.get(0))
            .unwrap()
            .map(|value| value.unwrap())
            .collect();
        assert_eq!(
            responses,
            [
                "null".to_owned(),
                mark.to_string(),
                store.workflow.to_string()
            ]
        );
    }

    #[test]
    fn nested_and_map_key_references_block_collection() {
        let version = "d".repeat(64);
        assert!(references(
            &json!({"previous":[{"version":version}]}),
            &version
        ));
        assert!(references(
            &json!({version.clone():{"pinned":true}}),
            &version
        ));
        assert!(!references(&json!({"version":"different"}), &version));
    }

    #[test]
    fn accepts_only_discriminated_control_receipts() {
        let id = "d".repeat(64);
        let mut response =
            json!({"format":SCAN,"id":id,"version":id,"fingerprint":id,"eligible_at":5});
        assert!(!control_receipt(None, &response).unwrap());
        assert!(!control_receipt(Some("versions"), &response).unwrap());
        assert!(control_receipt(Some("revision-scan"), &response).unwrap());
        response["arbitrary"] = json!({"version":id});
        assert!(control_receipt(Some("revision-scan"), &response).is_err());
        assert!(stored(r#"{"id":"first","id":"second"}"#).is_err());
    }

    #[test]
    fn enforces_exact_bounded_receipt_lists() {
        let first = "a".repeat(64);
        let second = "b".repeat(64);
        assert!(receipt_hashes(&json!([first, second])).is_ok());
        assert!(receipt_hashes(&json!([second, first])).is_err());
        assert!(receipt_hashes(&json!([first, first])).is_err());
        let mut budget = Budget(10);
        budget.charge(8).unwrap();
        assert_eq!(budget.charge(3).unwrap_err().code, "BUDGET_EXCEEDED");
    }
}
