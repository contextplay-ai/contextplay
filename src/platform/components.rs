//! Immutable component dependency metadata and branch-scoped revisions.
use super::*;
use std::collections::BTreeMap;

type Bindings = BTreeMap<String, BTreeSet<String>>;
type Graph = BTreeMap<String, BTreeSet<String>>;
type Contexts = BTreeMap<String, Value>;

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
enum Segment<'a> {
    Field(&'a str),
    Index(usize),
}

#[derive(Default)]
pub(super) struct PathBudget {
    bytes: usize,
    key_bytes: usize,
    slots: usize,
    nodes: usize,
}

type Slots<'a> = BTreeMap<Vec<Segment<'a>>, &'a str>;

/// Bound the borrowed traversal and charge each retained path before cloning its vector.
fn include_slots<'a>(value: &'a Value, budget: &mut PathBudget) -> Result<Slots<'a>> {
    fn walk<'a>(
        value: &'a Value,
        path: &mut Vec<Segment<'a>>,
        bytes: usize,
        out: &mut Slots<'a>,
        budget: &mut PathBudget,
    ) -> Result<()> {
        budget.nodes += 1;
        if path.len() > 40 || budget.nodes > 65_536 {
            return Err(invalid("Component source exceeds structural limits"));
        }
        let segment_bytes = std::mem::size_of::<Segment<'_>>();
        match value {
            Value::Object(fields) => {
                if let Some(key) = fields.get("$include") {
                    if fields.len() != 1 {
                        return Err(invalid("A fragment reference must be an entire value"));
                    }
                    let key = identifier(
                        key.as_str()
                            .ok_or_else(|| invalid("Expected a fragment reference"))?,
                    )?;
                    budget.bytes += bytes + key.len() + 64;
                    budget.slots += 1;
                    if budget.bytes > 1_048_576 || budget.slots > 4096 {
                        return Err(invalid(
                            "Component include paths exceed their aggregate limit",
                        ));
                    }
                    out.insert(path.clone(), key);
                    return Ok(());
                }
                for (key, child) in fields {
                    if key.len() > 256 {
                        return Err(invalid(
                            "Component source keys may contain at most 256 bytes",
                        ));
                    }
                    budget.key_bytes += key.len();
                    if budget.key_bytes > 1_048_576 {
                        return Err(invalid(
                            "Component source keys exceed their aggregate limit",
                        ));
                    }
                    path.push(Segment::Field(key));
                    walk(child, path, bytes + key.len() + segment_bytes, out, budget)?;
                    path.pop();
                }
            }
            Value::Array(items) => {
                for (index, child) in items.iter().enumerate() {
                    path.push(Segment::Index(index));
                    walk(child, path, bytes + segment_bytes, out, budget)?;
                    path.pop();
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut out = BTreeMap::new();
    walk(value, &mut Vec::new(), 0, &mut out, budget)?;
    Ok(out)
}

pub(super) fn validate_include_shape(value: &Value, budget: &mut PathBudget) -> Result<bool> {
    Ok(!include_slots(value, budget)?.is_empty())
}

fn descendants(root: &str, graph: &Graph) -> BTreeSet<String> {
    let mut pending = vec![root.to_owned()];
    let mut found = BTreeSet::new();
    while let Some(id) = pending.pop() {
        if found.insert(id.clone())
            && let Some(next) = graph.get(&id)
        {
            pending.extend(next.iter().cloned());
        }
    }
    found
}

fn context_dimension<'a>(path: &[Segment<'a>]) -> Result<Option<&'a str>> {
    match path.first() {
        None => Ok(None),
        Some(Segment::Field(key)) if runtime::discovery::DIMENSIONS.contains(key) => Ok(Some(key)),
        _ => Err(invalid(
            "Component contexts must use a registered context dimension",
        )),
    }
}

fn add_binding(
    map: &mut BTreeMap<String, Bindings>,
    fragment: &str,
    binding: &str,
    dimension: Option<&str>,
) {
    let fields = map
        .entry(fragment.to_owned())
        .or_default()
        .entry(binding.to_owned())
        .or_default();
    if let Some(name) = dimension {
        fields.insert(name.to_owned());
    } else {
        fields.extend(
            runtime::discovery::DIMENSIONS
                .into_iter()
                .map(str::to_owned),
        );
    }
}

pub(super) fn compile(
    sources: &serde_json::Map<String, Value>,
    ids: &Value,
    raw: &Contexts,
) -> Result<Value> {
    let ids = ids
        .as_object()
        .ok_or_else(|| invalid("component_ids must be a named map"))?;
    let mut unique = BTreeSet::new();
    for (fragment, component) in ids {
        let component = identifier(
            component
                .as_str()
                .ok_or_else(|| invalid("Expected a component ID"))?,
        )?;
        if !sources.contains_key(fragment) || !unique.insert(component) {
            return Err(invalid("Map each component ID once to a declared fragment"));
        }
    }
    let mut budget = PathBudget::default();
    let slots: BTreeMap<_, _> = sources
        .iter()
        .map(|(name, value)| Ok((name.as_str(), include_slots(value, &mut budget)?)))
        .collect::<Result<_>>()?;
    let graph: Graph = slots
        .iter()
        .map(|(key, entries)| {
            (
                (*key).to_owned(),
                entries.values().map(|child| (*child).to_owned()).collect(),
            )
        })
        .collect();
    let mut reverse = Graph::new();
    for (fragment, dependencies) in &graph {
        for dependency in dependencies {
            reverse
                .entry(dependency.clone())
                .or_default()
                .insert(fragment.clone());
        }
    }

    if graph.values().map(BTreeSet::len).sum::<usize>() > 4096 {
        return Err(invalid("Component graph exceeds its dependency limit"));
    }

    // Follow source paths rather than propagating the parent's whole binding.
    // A child referenced within one dimension of a whole context owns only
    // that dimension.
    let mut direct = BTreeMap::<String, Bindings>::new();
    let mut consumers = BTreeMap::<String, Bindings>::new();
    let mut visits = 0;
    for (binding, context) in raw {
        let initial = include_slots(context, &mut budget)?;
        let mut pending = Vec::new();
        for (path, fragment) in &initial {
            let dimension = context_dimension(path)?;
            add_binding(&mut direct, fragment, binding, dimension);
            pending.push((*fragment, dimension));
        }
        let mut seen = BTreeSet::new();
        while let Some((fragment, dimension)) = pending.pop() {
            if !seen.insert((fragment, dimension)) {
                continue;
            }
            add_binding(&mut consumers, fragment, binding, dimension);
            for (path, child) in &slots[fragment] {
                visits += 1;
                if visits > 65_536 {
                    return Err(invalid(
                        "Component bindings exceed the dependency expansion limit",
                    ));
                }
                let child_dimension = match dimension {
                    Some(_) => dimension,
                    None => context_dimension(path)?,
                };
                pending.push((child, child_dimension));
            }
            visits += 1;
            if visits > 65_536 {
                return Err(invalid(
                    "Component bindings exceed the dependency expansion limit",
                ));
            }
        }
    }
    let fingerprints: BTreeMap<_, _> = sources
        .iter()
        .map(|(key, value)| (key, digest(value)))
        .collect();
    let mut components = json!({});
    let mut bytes = 0;
    for (fragment, component) in ids {
        let id = component.as_str().expect("validated component ID");
        let lineage = descendants(fragment, &graph);
        let inputs: BTreeMap<_, _> = lineage
            .iter()
            .filter(|key| *key != fragment)
            .map(|key| {
                (
                    key,
                    json!({"component":ids.get(key),"source_sha256":fingerprints.get(key)}),
                )
            })
            .collect();
        let revision = digest(&json!({
            "format":"contextplay-component-v1","component":id,
            "source_sha256":fingerprints.get(fragment),"dependencies":inputs
        }));
        let affected = descendants(fragment, &reverse);
        let reverse_dependencies: Graph = affected
            .into_iter()
            .filter_map(|name| reverse.get(&name).map(|edges| (name, edges.clone())))
            .collect();
        let bindings = consumers.get(fragment).cloned().unwrap_or_default();
        let direct_bindings = direct.get(fragment).cloned().unwrap_or_default();
        let entry = json!({
            "fragment":fragment,"revision":revision,
            "bindings":bindings,"direct_bindings":direct_bindings,"reverse_dependencies":reverse_dependencies
        });
        bytes += entry.to_string().len();
        if bytes > 1_048_576 {
            return Err(invalid("Component dependency metadata exceeds one MiB"));
        }
        components[id] = entry;
    }
    Ok(components)
}

fn downstream(record: &Value, bindings: &Value) -> Result<BTreeSet<String>> {
    let mut graph = Graph::new();
    for edge in record["discovery"]["edges"]
        .as_array()
        .into_iter()
        .flatten()
    {
        graph
            .entry(required_str(edge, "from")?.to_owned())
            .or_default()
            .insert(required_str(edge, "to")?.to_owned());
    }
    let mut agents = BTreeSet::new();
    for key in bindings.as_object().into_iter().flatten().map(|(k, _)| k) {
        let (agent, _) = key
            .split_once('/')
            .ok_or_else(|| invalid("Invalid locked component binding"))?;
        agents.extend(descendants(agent, &graph));
    }
    Ok(agents)
}

/// Return authorized registrations that lock a project component.
pub(super) fn impact(
    db: &Connection,
    project: &str,
    component: &str,
    visible: Option<&BTreeSet<String>>,
) -> Result<Value> {
    identifier(component)?;
    let mut statement = db.prepare(
        "SELECT id,value FROM platform_objects WHERE project=?1 AND workflow='' AND resource='workflows'
         AND (?2 IS NULL OR id IN (SELECT value FROM json_each(?2))) ORDER BY id",
    )?;
    let visible = visible.map(|ids| json!(ids).to_string());
    let mut rows = statement.query(params![project, visible])?;
    let mut items = Vec::new();
    let mut bytes = 0;
    while let Some(row) = rows.next()? {
        let workflow: Value = decode(&row.get::<_, String>(1)?)?;
        if let Some(entry) = workflow["lock"]["components"].get(component) {
            let mut item = public_component(entry);
            item["id"] = json!(row.get::<_, String>(0)?);
            item["downstream_agents"] = json!(downstream(&workflow, &entry["bindings"])?);
            bytes += item.to_string().len() + 1;
            if bytes > 1_048_576 {
                return Err(Error::new(
                    "BUDGET_EXCEEDED",
                    "Visible component impact exceeds one MiB",
                ));
            }
            items.push(item);
        }
    }
    Ok(json!({"component":component,"scope":"visible_workflows","items":items}))
}

fn public_component(value: &Value) -> Value {
    json!({"fragment":value["fragment"],"revision":value["revision"],"bindings":value["bindings"],
        "direct_bindings":value["direct_bindings"],"reverse_dependencies":value["reverse_dependencies"]})
}

/// Return display-safe current component revisions for one authorized workflow version.
pub(super) fn state(
    db: &Connection,
    project: &str,
    workflow: &str,
    version: &str,
) -> Result<Value> {
    let document = get(db, project, workflow, "versions", version)?;
    let record = get(db, project, "", "workflows", workflow)?;
    let saved = get_optional(db, project, workflow, "component_states", version)?;
    let components: serde_json::Map<_, _> = saved.as_ref().unwrap_or(&record["lock"])["components"]
        .as_object()
        .into_iter()
        .flatten()
        .map(|(id, item)| (id.clone(), public_component(item)))
        .collect();
    let owned = saved.as_ref().map_or(&Value::Null, |value| &value["owned"]);
    let mut overrides = Bindings::new();
    for component in components.values() {
        for (binding, dimensions) in component["bindings"].as_object().into_iter().flatten() {
            let (agent, call) = binding
                .split_once('/')
                .ok_or_else(|| invalid("Invalid locked component binding"))?;
            for dimension in dimensions
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
            {
                if let Some(value) = document["context"][agent][call].get(dimension)
                    && owned[agent][call].get(dimension) != Some(value)
                {
                    overrides
                        .entry(binding.clone())
                        .or_default()
                        .insert(dimension.to_owned());
                }
            }
        }
    }
    let basis = if saved.is_some() {
        "component_revision"
    } else {
        "registration"
    };
    Ok(json!({"version":version,"components":components,"basis":basis,"overrides":overrides}))
}

/// Return the exact author-owned source pinned to one authorized component version.
pub(super) fn source(
    db: &Connection,
    project: &str,
    workflow: &str,
    version: &str,
    component: &str,
) -> Result<Value> {
    get(db, project, workflow, "versions", version)?;
    let record = get(db, project, "", "workflows", workflow)?;
    let saved = get_optional(db, project, workflow, "component_states", version)?;
    let lock = saved.as_ref().unwrap_or(&record["lock"]);
    let metadata = lock["components"].get(component).ok_or_else(missing)?;
    let fragment = identifier(required_str(metadata, "fragment")?)?;
    let revision = required_str(metadata, "revision")?;
    let source = lock["source"].get(fragment).ok_or_else(missing)?;
    let source_json = source.to_string();
    if source_json.len() > 2 * 1024 * 1024 {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Component source exceeds two MiB",
        ));
    }
    let basis = if saved.is_some() {
        "component_revision"
    } else {
        "registration"
    };
    Ok(
        json!({"version":version,"component":component,"fragment":fragment,"basis":basis,
        "revision":revision,"source_json":source_json}),
    )
}

pub(super) fn normalize_revision(mut input: Value) -> Result<Value> {
    let fields = input
        .as_object_mut()
        .ok_or_else(|| invalid("Expected a component revision object"))?;
    let text = match (
        fields.remove("replacement"),
        fields.remove("replacement_json"),
    ) {
        (Some(value), None) => value.to_string(),
        (None, Some(Value::String(text))) => text,
        _ => {
            return Err(invalid(
                "Supply exactly one replacement value or replacement_json string",
            ));
        }
    };
    if text.len() > 2 * 1024 * 1024 {
        return Err(invalid(
            "Component replacement JSON may contain at most two MiB",
        ));
    }
    let value = contextplay_plan::render::decode_unique(text.as_bytes()).map_err(|_| {
        invalid("Replacement must be valid JSON with unique object keys and integers between -9007199254740991 and 9007199254740991")
    })?;
    fields.insert("replacement".into(), value);
    Ok(input)
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Proposal {
    component: String,
    expected_revision: String,
    branch: String,
    expected_generation: u64,
    replacement: Value,
    preview: bool,
    expected_preview: Option<String>,
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn expanded(store: &Store, source: &Value) -> Result<(Value, Value)> {
    let record = &store.workflow;
    let mut manifest = record["manifest"].clone();
    let mut ids = json!({});
    if let Some(components) = record["lock"]["components"].as_object() {
        for (id, metadata) in components {
            ids[required_str(metadata, "fragment")?] = json!(id);
        }
    }
    manifest["fragments"] = source.clone();
    manifest["component_ids"] = ids;
    let raw = &record["lock"]["component_contexts"];
    for agent in manifest["agents"]
        .as_array_mut()
        .ok_or_else(|| invalid("Expected workflow agents"))?
    {
        let agent_id = required_str(agent, "id")?.to_owned();
        for call in agent["calls"]
            .as_array_mut()
            .ok_or_else(|| invalid("Expected agent calls"))?
        {
            let binding = format!("{agent_id}/{}", required_str(call, "id")?);
            if let Some(context) = raw.get(&binding) {
                call["context"] = context.clone();
            }
        }
    }
    let (manifest, lock) = authoring::lock(manifest)?;
    let discovery = runtime::invoke(store.service, &json!({"op":"validate","workflow":manifest}))?;
    if discovery["workflow_digest"] != digest(&manifest) {
        return Err(invalid(
            "Workflow cannot be represented identically in both runtimes",
        ));
    }
    runtime::discovery::verify(&manifest, &discovery)?;
    Ok((discovery, lock["components"].clone()))
}

fn discovered_context(discovery: &Value) -> Result<Contexts> {
    let mut out = BTreeMap::new();
    for agent in discovery["agents"]
        .as_array()
        .ok_or_else(|| invalid("Expected workflow agents"))?
    {
        let id = required_str(agent, "id")?;
        for call in agent["calls"]
            .as_array()
            .ok_or_else(|| invalid("Expected agent calls"))?
        {
            out.insert(
                format!("{id}/{}", required_str(call, "id")?),
                call["context"].clone(),
            );
        }
    }
    Ok(out)
}

fn set_override(edits: &mut Value, agent: &str, call: &str, field: &str, value: Option<&Value>) {
    if let Some(value) = value {
        edits[agent][call][field] = value.clone();
    } else if let Some(calls) = edits.get_mut(agent).and_then(Value::as_object_mut) {
        if let Some(fields) = calls.get_mut(call).and_then(Value::as_object_mut) {
            fields.remove(field);
            if fields.is_empty() {
                calls.remove(call);
            }
        }
        if calls.is_empty()
            && let Some(agents) = edits.as_object_mut()
        {
            agents.remove(agent);
        }
    }
}

fn overlay_changes(
    baseline: &Contexts,
    before: &Contexts,
    after: &Contexts,
    edits: &mut Value,
    owned: &mut Value,
) -> Result<Bindings> {
    let mut updated = Bindings::new();
    for (binding, next) in after {
        let old = before
            .get(binding)
            .and_then(Value::as_object)
            .ok_or_else(|| invalid("Missing prior binding context"))?;
        let next = next
            .as_object()
            .ok_or_else(|| invalid("Missing proposed binding context"))?;
        let (agent, call) = binding
            .split_once('/')
            .ok_or_else(|| invalid("Invalid component binding"))?;
        for field in old.keys().chain(next.keys()).collect::<BTreeSet<_>>() {
            let value = next.get(field);
            if old.get(field) == value {
                continue;
            }
            if edits[agent][call].get(field) != owned[agent][call].get(field) {
                return Err(Error::new(
                    "CONFLICT",
                    "The branch has an explicit override for an affected dimension",
                ));
            }
            let overlay = value
                .filter(|value| baseline.get(binding).and_then(|b| b.get(field)) != Some(*value));
            set_override(edits, agent, call, field, overlay);
            set_override(owned, agent, call, field, overlay);
            updated
                .entry(binding.clone())
                .or_default()
                .insert(field.clone());
        }
    }
    Ok(updated)
}

/// Preview or save one component revision on an existing workflow branch.
pub(super) fn propose(store: &Store, input: Value, tenant: Option<&str>) -> Result<Value> {
    let body: Proposal = serde_json::from_value(input.clone())
        .map_err(|_| invalid("Supply a complete component revision request"))?;
    if !valid_digest(&body.expected_revision)
        || body
            .expected_preview
            .as_deref()
            .is_some_and(|value| !valid_digest(value))
        || input.get("expected_preview").is_some_and(Value::is_null)
    {
        return Err(invalid(
            "Component revision and preview digests must be lowercase SHA-256",
        ));
    }
    identifier(&body.component)?;
    let branch = store.get("branches", identifier(&body.branch)?)?;
    let generation = require_generation(&input, &branch)?;
    debug_assert_eq!(generation, body.expected_generation);
    if body.preview == body.expected_preview.is_some() {
        return Err(invalid(
            "Supply expected_preview only when saving the inspected proposal",
        ));
    }
    let head = required_str(&branch, "version")?;
    let version = store.get("versions", head)?;
    let saved = store.optional("component_states", head)?;
    let stored = saved.as_ref().unwrap_or(&store.workflow["lock"]);
    let metadata = stored["components"]
        .get(&body.component)
        .ok_or_else(missing)?;
    if metadata["revision"] != body.expected_revision {
        return Err(Error::new(
            "STALE_GENERATION",
            "The branch component revision changed",
        ));
    }
    let fragment = required_str(metadata, "fragment")?;
    let mut source = stored["source"].clone();
    let prior_source = source.get(fragment).ok_or_else(missing)?;
    if include_slots(&body.replacement, &mut PathBudget::default())?
        != include_slots(prior_source, &mut PathBudget::default())?
    {
        return Err(invalid(
            "Component revisions must preserve the locked include topology",
        ));
    }
    if *prior_source == body.replacement {
        return Err(invalid("The component revision has no source change"));
    }
    let old_discovery = if saved.is_some() {
        expanded(store, &source)?.0
    } else {
        store.workflow["discovery"].clone()
    };
    source[fragment] = body.replacement;
    let (discovery, components) = expanded(store, &source)?;
    let baseline = discovered_context(&store.workflow["discovery"])?;
    let before = discovered_context(&old_discovery)?;
    let after = discovered_context(&discovery)?;
    adoption::Fence::load(store)?.shared(&before, &after)?;
    let mut edits = version["context"].clone();
    let mut owned = saved
        .as_ref()
        .map_or_else(|| json!({}), |state| state["owned"].clone());
    let changed = overlay_changes(&baseline, &before, &after, &mut edits, &mut owned)?;
    if changed.is_empty() || edits == version["context"] {
        return Err(invalid(
            "The component revision has no effective context change",
        ));
    }
    runtime::validate_context(store, &edits)?;
    let revision = &components[&body.component]["revision"];
    let digest = digest(&json!({
        "format":"contextplay-component-preview-v1","project":store.project,
        "workflow":store.id,"tenant":tenant,"actor":store.actor,"branch":body.branch,"generation":generation,
        "registered_lock":crate::core::digest(&store.workflow["lock"]),
        "head":head,"component":body.component,"source_revision":body.expected_revision,
        "revision":revision,"context":edits
    }));
    let mut result = json!({
        "component":body.component,"revision":revision,"branch":body.branch,"generation":generation,
        "changes":bounded_diff(&version["effective_context"],&effective_context(store,&edits))?,
        "bindings":changed,"preview_digest":digest
    });
    let changes_json = result["changes"].to_string();
    if changes_json.len() > 2 * 1024 * 1024 {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Component preview changes exceed two MiB",
        ));
    }
    if body.preview {
        result["changes_json"] = json!(changes_json);
        return Ok(result);
    }
    if body.expected_preview.as_deref() != Some(digest.as_str()) {
        return Err(Error::new(
            "STALE_PLAN",
            "Review a fresh component preview before saving",
        ));
    }
    let id = version_id(
        &store.workflow["discovery"]["workflow_digest"],
        &edits,
        Some(head),
    );
    if store.optional("versions", &id)?.is_some() {
        return Err(Error::new(
            "CONFLICT",
            "This version already exists; create the proposal from a different parent",
        ));
    }
    let updated = create_version(
        store,
        json!({"branch":body.branch,"expected_generation":generation,
        "parent_version":head,"context":edits}),
        None,
    )?;
    store.put(
        "component_states",
        &json!({"id":id,"source":source,"components":components,"owned":owned}),
    )?;
    result["generation"] = updated["branch"]["generation"].clone();
    result["version"] = updated;
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn replacement_encodings_are_exclusive_and_normalized() {
        let raw = json!({"replacement":null});
        assert_eq!(normalize_revision(raw.clone()).unwrap(), raw);
        assert_eq!(
            normalize_revision(json!({"replacement_json":" null "})).unwrap(),
            raw
        );
        for request in [
            json!({}),
            json!({"replacement":null,"replacement_json":"null"}),
            json!({"replacement_json":null}),
            json!({"replacement_json":"{\"key\":1,\"key\":2}"}),
            json!({"replacement_json":"9007199254740993"}),
            json!({"replacement":9007199254740993_u64}),
        ] {
            assert_eq!(
                normalize_revision(request).unwrap_err().code,
                "INVALID_INPUT"
            );
        }
    }

    #[test]
    fn long_and_repeated_include_paths_are_rejected_before_expansion() {
        let mut repeated = json!(vec![json!({"$include":"instruction"}); 600]);
        for index in 0..8 {
            repeated = json!({format!("{index}{}", "k".repeat(239)):repeated});
        }
        let mut budget = PathBudget::default();
        assert_eq!(
            include_slots(&repeated, &mut budget).unwrap_err().code,
            "INVALID_INPUT"
        );
        assert!(budget.slots < 600);
        assert!(budget.bytes > 1_048_576);

        let mut source = authored();
        source["fragments"]["unused"] = json!({"list":[{"k".repeat(257):"inert"}]});
        assert!(authoring::lock(source.clone()).is_err());
        source.as_object_mut().unwrap().remove("component_ids");
        assert!(authoring::lock(source).is_ok());
    }

    #[test]
    fn oversized_binding_ids_and_unknown_component_dimensions_are_rejected() {
        let mut source = authored();
        source["agents"][0]["id"] = json!("x".repeat(10_000));
        assert!(authoring::lock(source.clone()).is_err());
        source["agents"][0]["id"] = json!("fragment");
        source["agents"][0]["calls"][0]["id"] = json!("x".repeat(10_000));
        assert!(authoring::lock(source).is_err());
        let mut source = authored();
        source["fragments"]["prompt"]["unknown"] = json!({"$include":"instruction"});
        assert!(authoring::lock(source).is_err());
    }

    fn authored() -> Value {
        json!({
            "fragments":{
                "instruction":"private example",
                "prompt":{"system_prompt":{"$include":"instruction"},"user_prompt":"another private example"}
            },
            "component_ids":{"instruction":"shared-outline","prompt":"whole-context"},
            "agents":[
                {"id":"fragment","calls":[{"id":"prompt","context":{"$include":"prompt"}}]},
                {"id":"other","calls":[{"id":"call","context":{"few_shot":[{"$include":"instruction"}]}}]}
            ]
        })
    }

    #[test]
    fn component_maps_preserve_manifest_identity_and_nested_dimensions() {
        let source = authored();
        let (manifest, lock) = authoring::lock(source.clone()).unwrap();
        let mut old = source.clone();
        old.as_object_mut().unwrap().remove("component_ids");
        let (legacy, old_lock) = authoring::lock(old).unwrap();
        assert_eq!(digest(&manifest), digest(&legacy));
        assert_eq!(old_lock["format"], 1);
        assert_eq!(lock["format"], 2);
        let child = &lock["components"]["shared-outline"];
        assert_eq!(
            child["bindings"]["fragment/prompt"],
            json!(["system_prompt"])
        );
        assert_eq!(child["bindings"]["other/call"], json!(["few_shot"]));
        assert!(child["direct_bindings"].get("fragment/prompt").is_none());
        assert_eq!(
            child["reverse_dependencies"]["instruction"],
            json!(["prompt"])
        );
        assert_eq!(
            lock["components"]["whole-context"]["bindings"]["fragment/prompt"]
                .as_array()
                .unwrap()
                .len(),
            11
        );
        let mut edited = source;
        edited["fragments"]["instruction"] = json!("another approved value");
        let (_, updated) = authoring::lock(edited.clone()).unwrap();
        assert_ne!(
            updated["components"]["whole-context"]["revision"],
            lock["components"]["whole-context"]["revision"]
        );
        edited["component_ids"]["prompt"] = json!("shared-outline");
        assert!(authoring::lock(edited).is_err());
    }

    #[test]
    fn hidden_records_do_not_affect_impact_or_expose_source_values() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE platform_objects(project TEXT, workflow TEXT, resource TEXT, id TEXT, value TEXT,
                                           PRIMARY KEY(project,workflow,resource,id));",
        ).unwrap();
        let (_, lock) = authoring::lock(authored()).unwrap();
        let workflow = json!({"id":"shown","lock":lock,"discovery":{
            "edges":[{"from":"fragment","to":"sink"},{"from":"sink","to":"tail"}]
        }});
        put(&db, "test", "", "workflows", "shown", &workflow).unwrap();
        db.execute(
            "INSERT INTO platform_objects VALUES('test','','workflows','hidden','malformed')",
            [],
        )
        .unwrap();
        let visible = BTreeSet::from(["shown".to_owned()]);
        let report = impact(&db, "test", "shared-outline", Some(&visible)).unwrap();
        assert_eq!(report["items"][0]["id"], "shown");
        assert_eq!(
            report["items"][0]["downstream_agents"],
            json!(["fragment", "other", "sink", "tail"])
        );
        assert!(!report.to_string().contains("private example"));
        assert!(!report.to_string().contains("hidden"));
        assert!(impact(&db, "test", "shared-outline", None).is_err());
    }

    #[test]
    fn component_overlay_preserves_other_edits_and_rejects_conflicts() {
        let baseline = BTreeMap::from([(
            "agent/call".into(),
            json!({"system_prompt":"original","user_prompt":"old"}),
        )]);
        let after = BTreeMap::from([(
            "agent/call".into(),
            json!({"system_prompt":"revised","user_prompt":"old"}),
        )]);
        let mut edits = json!({"agent":{"call":{"user_prompt":"private override"}}});
        let mut owned = json!({});
        overlay_changes(&baseline, &baseline, &after, &mut edits, &mut owned).unwrap();
        assert_eq!(edits["agent"]["call"]["user_prompt"], "private override");
        assert_eq!(edits["agent"]["call"]["system_prompt"], "revised");
        let mut conflict = edits.clone();
        conflict["agent"]["call"]["system_prompt"] = json!("different override");
        assert_eq!(
            overlay_changes(&baseline, &after, &baseline, &mut conflict, &mut owned)
                .unwrap_err()
                .code,
            "CONFLICT"
        );
        overlay_changes(&baseline, &after, &baseline, &mut edits, &mut owned).unwrap();
        assert!(edits["agent"]["call"].get("system_prompt").is_none());
        assert_eq!(edits["agent"]["call"]["user_prompt"], "private override");
    }

    #[test]
    fn state_reports_manual_shadows_without_exposing_values() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE platform_objects(project TEXT, workflow TEXT, resource TEXT, id TEXT, value TEXT,
                                           PRIMARY KEY(project,workflow,resource,id));",
        )
        .unwrap();
        let (_, lock) = authoring::lock(authored()).unwrap();
        put(
            &db,
            "test",
            "",
            "workflows",
            "wf",
            &json!({"id":"wf","lock":lock}),
        )
        .unwrap();
        put(
            &db,
            "test",
            "wf",
            "versions",
            "base",
            &json!({"id":"base","context":{}}),
        )
        .unwrap();
        let edits = json!({"fragment":{"prompt":{
            "system_prompt":"private system","user_prompt":"private user"
        }},"other":{"call":{"model":"unrelated private override"}}});
        for id in ["manual", "saved"] {
            put(
                &db,
                "test",
                "wf",
                "versions",
                id,
                &json!({"id":id,"context":edits}),
            )
            .unwrap();
        }
        let saved = json!({"id":"saved","components":lock["components"],
            "owned":{"fragment":{"prompt":{"system_prompt":"private system"}}}});
        put(&db, "test", "wf", "component_states", "saved", &saved).unwrap();
        let base = state(&db, "test", "wf", "base").unwrap();
        let manual = state(&db, "test", "wf", "manual").unwrap();
        let current = state(&db, "test", "wf", "saved").unwrap();
        assert_eq!(base["basis"], "registration");
        assert_eq!(manual["basis"], "registration");
        assert_eq!(current["basis"], "component_revision");
        assert_eq!(base["overrides"], json!({}));
        assert_eq!(
            manual["overrides"],
            json!({"fragment/prompt":["system_prompt","user_prompt"]})
        );
        assert_eq!(
            current["overrides"],
            json!({"fragment/prompt":["user_prompt"]})
        );
        assert!(!manual.to_string().contains("private"));
        assert!(!current.to_string().contains("private"));
    }
}
