//! Immutable fragment locks and three-way merging by stable agent, call and dimension.
use super::*;
use std::collections::{BTreeMap, VecDeque};

/// Resolve explicit fragment references only inside author-owned call contexts.
/// A user-supplied variable value is never passed through this traversal.
pub(super) fn lock(mut manifest: Value) -> Result<(Value, Value)> {
    let component_ids = manifest
        .as_object_mut()
        .and_then(|m| m.remove("component_ids"));
    let sources = manifest
        .as_object_mut()
        .and_then(|m| m.remove("fragments"))
        .unwrap_or_else(|| json!({}));
    let map = sources
        .as_object()
        .ok_or_else(|| invalid("fragments must be a named map"))?;
    if map.len() > 256 {
        return Err(invalid("At most 256 fragments are supported"));
    }
    let mut resolver = Resolver {
        source: map,
        stack: BTreeSet::new(),
        locked: BTreeMap::new(),
        used_by: BTreeMap::new(),
        steps: 0,
        bytes: 0,
    };
    let mut component_budget = super::components::PathBudget::default();
    if component_ids.is_some() {
        for source in map.values() {
            super::components::validate_include_shape(source, &mut component_budget)?;
        }
    }
    for key in map.keys() {
        resolver.fragment(identifier(key)?, 0)?;
    }
    let mut raw_contexts = BTreeMap::new();
    for agent in manifest["agents"]
        .as_array_mut()
        .ok_or_else(|| invalid("Expected workflow agents"))?
    {
        let name = identifier(required_str(agent, "id")?)?.to_owned();
        for call in agent["calls"]
            .as_array_mut()
            .ok_or_else(|| invalid("Expected agent calls"))?
        {
            let binding = format!("{name}/{}", identifier(required_str(call, "id")?)?);
            if component_ids.is_some()
                && super::components::validate_include_shape(
                    &call["context"],
                    &mut component_budget,
                )?
            {
                raw_contexts.insert(binding.clone(), call["context"].clone());
            }
            call["context"] = resolver.expand(&call["context"], &binding, 0)?.value;
        }
    }
    let entries=resolver.locked.iter().map(|(key,value)|json!({"name":key,"digest":digest(&value.value),"consumers":resolver.used_by.get(key).cloned().unwrap_or_default()})).collect::<Vec<_>>();
    let mut locked = json!({"format":1,"renderer":"contextplay.runtime.v1","fragments":entries,"source":sources});
    if let Some(ids) = component_ids {
        locked["format"] = json!(2);
        locked["components"] = super::components::compile(map, &ids, &raw_contexts)?;
        locked["component_contexts"] = json!(raw_contexts);
    }
    Ok((manifest, locked))
}

struct Resolver<'a> {
    source: &'a serde_json::Map<String, Value>,
    stack: BTreeSet<String>,
    locked: BTreeMap<String, Expanded>,
    used_by: BTreeMap<String, BTreeSet<String>>,
    steps: usize,
    bytes: usize,
}

const MAX_FRAGMENT_HEIGHT: usize = 24;
const MAX_RESOLVED_DEPTH: usize = 40;

/// Cache the relative value depth and number of fragments along the longest dependency path.
struct Expanded {
    value: Value,
    depth: usize,
    height: usize,
}

impl Expanded {
    fn leaf(value: Value) -> Self {
        Self {
            value,
            depth: 0,
            height: 0,
        }
    }

    fn include_child(&mut self, child: &Self) {
        self.depth = self.depth.max(child.depth + 1);
        self.height = self.height.max(child.height);
    }
}

impl Resolver<'_> {
    fn fragment(&mut self, key: &str, depth: usize) -> Result<()> {
        if let Some(cached) = self.locked.get(key) {
            if depth + cached.depth > MAX_RESOLVED_DEPTH {
                return Err(invalid("Fragment expansion exceeds structural limits"));
            }
            if self.stack.len() + cached.height > MAX_FRAGMENT_HEIGHT {
                return Err(invalid("Include cycle or excessive dependency depth"));
            }
            return Ok(());
        }
        if self.stack.len() >= MAX_FRAGMENT_HEIGHT || !self.stack.insert(key.to_owned()) {
            return Err(invalid("Include cycle or excessive dependency depth"));
        }
        let source = self
            .source
            .get(key)
            .ok_or_else(|| invalid(format!("Missing fragment {key}")))?;
        let mut expanded = self.expand(source, &format!("fragment/{key}"), depth)?;
        expanded.height += 1;
        self.stack.remove(key);
        self.locked.insert(key.to_owned(), expanded);
        Ok(())
    }
    fn expand(&mut self, value: &Value, owner: &str, depth: usize) -> Result<Expanded> {
        self.steps += 1;
        if depth > MAX_RESOLVED_DEPTH || self.steps > 65_536 {
            return Err(invalid("Fragment expansion exceeds structural limits"));
        }
        match value {
            Value::Object(fields) if fields.contains_key("$include") => {
                if fields.len() != 1 {
                    return Err(invalid("A fragment reference must be an entire value"));
                }
                let key = identifier(required_str(value, "$include")?)?;
                self.fragment(key, depth)?;
                let resolved = &self.locked[key];
                self.bytes += resolved.value.to_string().len();
                if self.bytes > 1_048_576 {
                    return Err(invalid("Expanded fragments exceed one MiB"));
                }
                self.used_by
                    .entry(key.to_owned())
                    .or_default()
                    .insert(owner.to_owned());
                Ok(Expanded {
                    value: resolved.value.clone(),
                    depth: resolved.depth,
                    height: resolved.height,
                })
            }
            Value::Object(map) => {
                let mut out = Expanded::leaf(json!({}));
                for (key, child) in map {
                    let child = self.expand(child, owner, depth + 1)?;
                    out.include_child(&child);
                    out.value[key] = child.value;
                }
                Ok(out)
            }
            Value::Array(items) => {
                let mut elements = Vec::new();
                let mut out = Expanded::leaf(Value::Null);
                for child in items {
                    let child = self.expand(child, owner, depth + 1)?;
                    out.include_child(&child);
                    elements.push(child.value);
                }
                out.value = Value::Array(elements);
                Ok(out)
            }
            _ => Ok(Expanded::leaf(value.clone())),
        }
    }
}

pub(super) fn git_origin(input: &Value) -> Result<Value> {
    let Some(origin) = input.get("origin") else {
        return Ok(Value::Null);
    };
    let commit = required_str(origin, "commit")?;
    let path = required_str(origin, "path")?;
    if origin["kind"] != "git"
        || !matches!(commit.len(), 40 | 64)
        || !commit.bytes().all(|c| c.is_ascii_hexdigit())
        || !std::path::Path::new(path)
            .components()
            .all(|p| matches!(p, std::path::Component::Normal(_)))
    {
        return Err(invalid("Expected a Git commit and a relative source path"));
    }
    Ok(json!({"kind":"git","commit":commit,"path":path,"source_digest":digest(&input["manifest"])}))
}

fn ancestor(store: &Store, head: &str, base: &str) -> Result<bool> {
    let mut queue = VecDeque::from([head.to_owned()]);
    let mut visited = BTreeSet::new();
    while let Some(id) = queue.pop_front() {
        if id == base {
            return Ok(true);
        }
        if !visited.insert(id.clone()) {
            continue;
        }
        let revision = store.get("versions", &id)?;
        if let Some(id) = revision["parent_version"].as_str() {
            queue.push_back(id.to_owned())
        }
        if let Some(edge) = store.optional("merges", &id)?
            && let Some(other) = edge["source"].as_str()
        {
            queue.push_back(other.to_owned());
        }
    }
    Ok(false)
}

/// A context dimension is the unit of conflict. Never merge a tool schema or an ordered
/// list positionally. Compute from effective values so deleting an override is explicit.
pub(super) fn merge(store: &Store, input: Value) -> Result<Value> {
    let branch = store.get("branches", required_str(&input, "branch")?)?;
    let generation = require_generation(&input, &branch)?;
    let head = required_str(&branch, "version")?;
    let incoming = required_str(&input, "source")?;
    let base = required_str(&input, "base")?;
    if !ancestor(store, head, base)? || !ancestor(store, incoming, base)? {
        return Err(invalid(
            "The supplied merge base must be an ancestor of both revisions",
        ));
    }
    let base_doc = store.get("versions", base)?;
    let left = store.get("versions", head)?;
    let right = store.get("versions", incoming)?;
    let defaults = effective_context(store, &json!({}));
    let mut edits = json!({});
    let mut conflicts = Vec::new();
    for (agent, calls) in defaults.as_object().expect("validated workflow") {
        for (call, fields) in calls.as_object().expect("validated calls") {
            for (field, default) in fields.as_object().expect("validated dimensions") {
                let original = &base_doc["effective_context"][agent][call][field];
                let ours = &left["effective_context"][agent][call][field];
                let theirs = &right["effective_context"][agent][call][field];
                let selected = if ours == theirs || theirs == original {
                    ours
                } else if ours == original {
                    theirs
                } else {
                    conflicts.push(format!("/{agent}/{call}/{field}"));
                    continue;
                };
                if selected != default {
                    edits[agent][call][field] = selected.clone();
                }
            }
        }
    }
    if !conflicts.is_empty() {
        return Err(Error::new(
            "CONFLICT",
            format!("Both branches changed {}", conflicts.join(", ")),
        ));
    }
    adoption::check_edit(store, &left, &edits)?;
    runtime::validate_context(store, &edits)?;
    if input["preview"] == true {
        return Ok(
            json!({"base":base,"source":incoming,"generation":generation,"context":edits,
            "changes":diff(&left["effective_context"],&effective_context(store,&edits))}),
        );
    }
    if input["preview"] != false {
        return Err(invalid("Supply preview true to inspect or false to merge"));
    }
    let mut version = version_document(store, &edits, Some(head), store.actor);
    let id = digest(&json!({"kind":"merge","version":version["id"],"source":incoming,"base":base}));
    version["id"] = json!(id);
    version["merge_parent"] = json!(incoming);
    if let Some(existing) = store.optional("versions", &id)? {
        version = existing
    } else {
        store.put("versions", &version)?;
        store.put("merges",&json!({"id":id,"base":base,"source":incoming,"target":head,"actor":store.actor,"created_at":now()}))?;
    }
    let mut updated = branch;
    updated["generation"] = json!(generation + 1);
    updated["version"] = json!(id);
    store.replace("branches", &updated)?;
    version["branch"] = updated;
    Ok(version)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unused_chain(length: usize, layers: usize, leaf_first: bool) -> Value {
        let name = |index| {
            let ordered = if leaf_first {
                length - 1 - index
            } else {
                index
            };
            format!("fragment-{ordered:03}")
        };
        let mut sources = json!({});
        for index in 0..length {
            let mut value = if index + 1 == length {
                json!("end")
            } else {
                json!({"$include":name(index+1)})
            };
            if index + 1 != length {
                for layer in 0..layers {
                    value = if layer % 2 == 0 {
                        json!({"nested":value})
                    } else {
                        json!([value])
                    };
                }
            }
            sources[&name(index)] = value;
        }
        json!({"fragments":sources,"agents":[{"id":"a","calls":[{"id":"c","context":{}}]}]})
    }

    #[test]
    fn cached_and_uncached_unused_chains_enforce_dependency_height() {
        for leaf_first in [true, false] {
            assert!(lock(unused_chain(24, 0, leaf_first)).is_ok());
            let error = lock(unused_chain(25, 0, leaf_first)).unwrap_err();
            assert!(error.message.contains("dependency depth"));
        }
    }

    #[test]
    fn cached_and_uncached_unused_chains_enforce_resolved_value_depth() {
        for leaf_first in [true, false] {
            assert!(lock(unused_chain(21, 2, leaf_first)).is_ok());
            let error = lock(unused_chain(22, 2, leaf_first)).unwrap_err();
            assert!(error.message.contains("structural limits"));
        }
        // A source-first chain with locally valid but deeply nested fragments
        // must stop during descent, before expanding the deepest dependency.
        let mut source_first = unused_chain(24, 40, false);
        source_first["fragments"]["fragment-023"] = json!({"$include":"missing"});
        assert!(
            lock(source_first)
                .unwrap_err()
                .message
                .contains("structural limits")
        );
        let mut used = unused_chain(21, 2, false);
        used["agents"][0]["calls"][0]["context"] =
            json!({"system_prompt":{"$include":"fragment-000"}});
        assert!(
            lock(used)
                .unwrap_err()
                .message
                .contains("structural limits")
        );
    }

    #[test]
    fn lock_pins_each_direct_and_transitive_consumer() {
        let source = json!({"fragments":{"a":"one","b":{"$include":"a"}},"agents":[{"id":"analysis","calls":[{"id":"review","context":{"system_prompt":{"$include":"b"}}}]}]});
        let (resolved, locked) = lock(source.clone()).unwrap();
        assert_eq!(
            resolved["agents"][0]["calls"][0]["context"]["system_prompt"],
            "one"
        );
        assert_eq!(locked["fragments"][0]["consumers"], json!(["fragment/b"]));
        assert_eq!(
            locked["fragments"][1]["consumers"],
            json!(["analysis/review"])
        );
        let mut cycle = source;
        cycle["fragments"]["a"] = json!({"$include":"b"});
        assert!(lock(cycle.clone()).is_err());
        cycle["fragments"]["a"] = json!({"$include":"missing"});
        assert!(lock(cycle).is_err());
    }
}
