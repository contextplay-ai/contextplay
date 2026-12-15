//! Literal dotted lookups with bounded, nonrecursive substitution.

use super::{Error, MAX_EXPANDED, Outcome, canonical, digest_bytes, unicode};
use serde_json::{Map, Value, json};
use std::collections::HashMap;

pub(super) struct Template<'a> {
    sources: &'a Value,
    pub reads: Vec<Value>,
    cache: HashMap<String, Resolved<'a>>,
    read_bytes: usize,
}

struct Resolved<'a> {
    item: &'a Value,
    digest: String,
    size: usize,
    origin: String,
    substituted: bool,
}

impl<'a> Template<'a> {
    pub fn new(sources: &'a Value) -> Self {
        Self {
            sources,
            reads: Vec::new(),
            cache: HashMap::new(),
            read_bytes: 0,
        }
    }

    fn resolve(&mut self, pointer: &str) -> Outcome<&Resolved<'a>> {
        if !self.cache.contains_key(pointer) {
            let mut item = self.sources;
            for segment in pointer.split('.') {
                item = item
                    .as_object()
                    .and_then(|object| object.get(segment))
                    .ok_or(Error::SourceMissing)?;
            }
            let mut fields = pointer.split('.');
            let root = fields.next().unwrap_or_default();
            let origin = if root == "upstream" {
                fields
                    .next()
                    .and_then(|field| self.sources["upstream_origins"].get(field))
                    .and_then(Value::as_str)
                    .filter(|origin| !origin.is_empty())
                    .unwrap_or(root)
            } else {
                root
            };
            // Determine every size before cloning it into a rendered group. Cache references
            // and hashes, and never retain serialized copies of overlapping sources.
            let bytes = canonical(item)?;
            let digest = digest_bytes(&bytes);
            let size = bytes.len();
            drop(bytes);
            self.cache.insert(
                pointer.to_owned(),
                Resolved {
                    item,
                    digest,
                    size,
                    origin: origin.to_owned(),
                    substituted: origin == "explicit_substitution",
                },
            );
        }
        let value = &self.cache[pointer];
        let read = json!({
            "source": pointer, "digest": value.digest,
            "origin": value.origin, "substituted": value.substituted,
        });
        self.read_bytes += canonical(&read)?.len() + 1;
        if self.read_bytes > super::MAX_OUTPUT {
            return Err(Error::ContextLimit);
        }
        self.reads.push(read);
        Ok(value)
    }

    pub fn text(&mut self, text: &str, limit: usize) -> Outcome<String> {
        let value = self.string(text, &mut limit.min(MAX_EXPANDED), None)?;
        match value {
            Value::String(value) => Ok(value),
            _ => String::from_utf8(canonical(&value)?).map_err(|_| Error::InvalidInput),
        }
    }

    pub fn history(&mut self, value: &Value, limit: usize, parts_left: usize) -> Outcome<Value> {
        self.value(value, &mut limit.min(MAX_EXPANDED), Some(parts_left))
    }

    fn value(
        &mut self,
        value: &Value,
        left: &mut usize,
        parts_left: Option<usize>,
    ) -> Outcome<Value> {
        match value {
            Value::String(string) => self.string(string, left, parts_left),
            Value::Array(items) => {
                if parts_left.is_some_and(|limit| items.len() > limit) {
                    return Err(Error::ContextLimit);
                }
                take(left, items.len().max(1))?;
                items
                    .iter()
                    .map(|item| self.value(item, left, None))
                    .collect()
            }
            Value::Object(object) => {
                let mut keys: Vec<_> = object.keys().collect();
                keys.sort_unstable_by(|a, b| a.encode_utf16().cmp(b.encode_utf16()));
                let mut result = Map::new();
                for key in keys {
                    take(left, key.len() + 3)?;
                    result.insert(key.clone(), self.value(&object[key], left, None)?);
                }
                Ok(result.into())
            }
            _ => {
                take(left, 1)?;
                Ok(value.clone())
            }
        }
    }

    fn string(
        &mut self,
        text: &str,
        left: &mut usize,
        parts_left: Option<usize>,
    ) -> Outcome<Value> {
        let slots = slots(text);
        if let [(0, end, pointer)] = slots.as_slice()
            && *end == text.len()
        {
            let resolved = self.resolve(pointer)?;
            if resolved
                .item
                .as_array()
                .is_some_and(|parts| parts_left.is_some_and(|limit| parts.len() > limit))
            {
                return Err(Error::ContextLimit);
            }
            let bytes = match resolved.item {
                Value::String(string) => string.len(),
                _ => resolved.size,
            };
            take(left, bytes)?;
            return Ok(resolved.item.clone());
        }

        let mut residue = String::new();
        let mut cursor = 0;
        for &(start, end, _) in &slots {
            residue.push_str(&text[cursor..start]);
            cursor = end;
        }
        residue.push_str(&text[cursor..]);
        if residue.contains("{{") || residue.contains("}}") {
            return Err(Error::InvalidTemplate);
        }
        take(left, residue.len())?;
        let mut rendered = String::new();
        cursor = 0;
        for (start, end, pointer) in slots {
            rendered.push_str(&text[cursor..start]);
            let resolved = self.resolve(pointer)?;
            if let Some(text) = resolved.item.as_str() {
                take(left, text.len())?;
                rendered.push_str(text);
            } else {
                take(left, resolved.size)?;
                let bytes = canonical(resolved.item)?;
                rendered.push_str(std::str::from_utf8(&bytes).map_err(|_| Error::InvalidInput)?);
            }
            cursor = end;
        }
        rendered.push_str(&text[cursor..]);
        Ok(rendered.into())
    }
}

fn take(left: &mut usize, bytes: usize) -> Outcome<()> {
    *left = left.checked_sub(bytes).ok_or(Error::ContextLimit)?;
    Ok(())
}

fn slots(text: &str) -> Vec<(usize, usize, &str)> {
    let mut cursor = 0;
    let mut spans = Vec::new();
    while let Some(offset) = text[cursor..].find("{{") {
        let start = cursor + offset;
        if let Some((end, pointer)) = slot(&text[start + 2..]) {
            cursor = start + 2 + end;
            spans.push((start, cursor, pointer));
        } else {
            cursor = start + 1;
        }
    }
    spans
}

fn slot(text: &str) -> Option<(usize, &str)> {
    let pointer = text.trim_start_matches(unicode::space);
    let mut rest = pointer;
    loop {
        if !rest.as_bytes().first()?.is_ascii_alphabetic() {
            return None;
        }
        rest = rest[1..].trim_start_matches(|ch| unicode::word(ch) || ch == '-');
        if let Some(after_dot) = rest.strip_prefix('.') {
            rest = after_dot;
        } else {
            break;
        }
    }
    let end_of_pointer = pointer.len() - rest.len();
    let suffix = rest.trim_start_matches(unicode::space).strip_prefix("}}")?;
    Some((text.len() - suffix.len(), &pointer[..end_of_pointer]))
}
