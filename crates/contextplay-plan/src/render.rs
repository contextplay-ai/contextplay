//! Pure registered request rendering over host-resolved, authorized inputs.

mod history;
mod input;
mod template;
mod unicode;

pub use input::decode_unique;
use input::{Chunk, Input};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use template::Template;

/// Version of the registered request rendering contract.
pub const FORMAT: &str = "contextplay-render-v1";
const MAX_EXPANDED: usize = 4 * 1024 * 1024;
const MAX_OUTPUT: usize = 16 * 1024 * 1024;
const MAX_PARTS: usize = 32_768;

#[derive(Clone, Copy)]
enum Error {
    InvalidInput,
    SourceMissing,
    InvalidTemplate,
    InvalidHistory,
    ContextLimit,
    InvalidMedia,
    ProviderUnsupported,
}

type Outcome<T> = Result<T, Error>;

impl Error {
    fn response(self) -> Value {
        let code = match self {
            Self::InvalidInput => "INVALID_INPUT",
            Self::SourceMissing => "SOURCE_MISSING",
            Self::InvalidTemplate => "INVALID_TEMPLATE",
            Self::InvalidHistory => "INVALID_HISTORY",
            Self::ContextLimit => "CONTEXT_LIMIT",
            Self::InvalidMedia => "INVALID_MEDIA",
            Self::ProviderUnsupported => "PROVIDER_UNSUPPORTED",
        };
        json!({"format": FORMAT, "ok": false, "code": code})
    }
}

fn canonical(value: &Value) -> Outcome<Vec<u8>> {
    serde_json_canonicalizer::to_vec(value).map_err(|_| Error::InvalidInput)
}

fn digest_bytes(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn digest(value: &Value) -> Outcome<String> {
    Ok(digest_bytes(&canonical(value)?))
}

/// Decode a bounded, duplicate-free UTF-8 JSON document and render a canonical response.
pub fn render_json(bytes: &[u8]) -> Result<Vec<u8>, serde_json::Error> {
    let result = input::decode(bytes).and_then(|document| build(&document));
    match result {
        Ok(value) => {
            let bytes = serde_json_canonicalizer::to_vec(&value)?;
            if bytes.len() <= MAX_OUTPUT {
                return Ok(bytes);
            }
            serde_json_canonicalizer::to_vec(&Error::ContextLimit.response())
        }
        Err(error) => serde_json_canonicalizer::to_vec(&error.response()),
    }
}

/// Render an already decoded document from a trusted host, returning a versioned envelope.
pub fn render(document: &Value) -> Value {
    let result = build(document).and_then(|value| {
        if canonical(&value)?.len() > MAX_OUTPUT {
            Err(Error::ContextLimit)
        } else {
            Ok(value)
        }
    });
    result.unwrap_or_else(Error::response)
}

struct Group {
    dimension: &'static str,
    key: String,
    messages: Value,
    source: Map<String, Value>,
    byte_count: usize,
    rendered_digest: String,
}

impl Group {
    fn new(
        dimension: &'static str,
        key: String,
        messages: Vec<Value>,
        source: Map<String, Value>,
    ) -> Self {
        Self {
            dimension,
            key,
            messages: messages.into(),
            source,
            byte_count: 0,
            rendered_digest: String::new(),
        }
    }

    fn message(&self) -> &[Value] {
        self.messages.as_array().expect("group holds an array")
    }

    fn report(&self, position: Option<usize>) -> Value {
        let mut row = self.source.clone();
        row.entry("digest")
            .or_insert_with(|| self.rendered_digest.clone().into());
        row.insert(
            "rendered_digest".to_owned(),
            self.rendered_digest.clone().into(),
        );
        row.insert("dimension".to_owned(), self.dimension.into());
        row.insert("key".to_owned(), self.key.clone().into());
        if let Some(index) = position {
            row.insert(
                "messages".to_owned(),
                json!((index..index + self.message().len()).collect::<Vec<_>>()),
            );
        } else {
            row.insert("reason".to_owned(), "context_window".into());
        }
        row.into()
    }
}

struct Groups {
    groups: Vec<Group>,
    bytes_left: usize,
    parts_left: usize,
}

impl Groups {
    fn new() -> Self {
        Self {
            groups: Vec::new(),
            bytes_left: MAX_EXPANDED,
            parts_left: MAX_PARTS,
        }
    }

    fn push(&mut self, mut group: Group) -> Outcome<()> {
        let bytes = canonical(&group.messages)?;
        self.bytes_left = self
            .bytes_left
            .checked_sub(bytes.len())
            .ok_or(Error::ContextLimit)?;
        for message in group.message() {
            let parts = message["content"].as_array().map_or(1, Vec::len);
            self.parts_left = self
                .parts_left
                .checked_sub(parts)
                .ok_or(Error::ContextLimit)?;
        }
        group.byte_count = bytes.len();
        group.rendered_digest = digest_bytes(&bytes);
        self.groups.push(group);
        Ok(())
    }

    fn text(
        &mut self,
        dimension: &'static str,
        key: &str,
        role: &str,
        value: String,
        source: Map<String, Value>,
    ) -> Outcome<()> {
        self.push(Group::new(
            dimension,
            key.to_owned(),
            vec![message(role, value)],
            source,
        ))
    }
}

fn message(role: &str, value: String) -> Value {
    json!({"role": role, "content": value})
}

fn words(value: &str) -> impl Iterator<Item = &str> {
    value
        .split(|ch| !unicode::word(ch))
        .filter(|word| !word.is_empty())
}

fn retrieval(groups: &mut Groups, input: &Input<'_>, query: String) -> Outcome<Value> {
    let folded = unicode::fold(&query);
    let query_words: HashSet<_> = words(&folded).collect();
    let mut ranked: Vec<_> = input
        .context
        .rag
        .chunks
        .iter()
        .map(|chunk| {
            let folded_chunk = unicode::fold(&chunk.text);
            let unique: HashSet<_> = words(&folded_chunk)
                .filter(|word| query_words.contains(word))
                .collect();
            (unique.len(), chunk)
        })
        .collect();
    ranked.sort_unstable_by(|(score, chunk), (other, other_chunk)| {
        other.cmp(score).then_with(|| chunk.id.cmp(&other_chunk.id))
    });
    let mut candidates = Vec::new();
    for (
        index,
        (
            score,
            Chunk {
                id,
                document,
                version,
                text,
            },
        ),
    ) in ranked.into_iter().enumerate()
    {
        let rank = index + 1;
        let selected = rank <= input.context.rag.top_k && score >= input.context.rag.min_score;
        let source = Map::from_iter([
            ("document".into(), document.clone().into()),
            ("version".into(), version.clone().into()),
            ("rank".into(), rank.into()),
            ("score".into(), score.into()),
            (
                "digest".into(),
                digest(&Value::String(text.clone()))?.into(),
            ),
        ]);
        let mut candidate = source.clone();
        candidate.insert("id".into(), id.clone().into());
        candidate.insert("selected".into(), selected.into());
        candidates.push(Value::Object(candidate));
        if selected {
            groups.text(
                "rag",
                id,
                "user",
                format!("Retrieved evidence ({document}/{id}): {text}"),
                source,
            )?;
        }
    }
    Ok(json!({"query": query, "candidates": candidates}))
}

fn build(document: &Value) -> Outcome<Value> {
    let input = input::validate(document)?;
    let context = &input.context;
    let mut template = Template::new(input.sources);
    let mut groups = Groups::new();
    if !context.system_prompt.is_empty() {
        let value = template.text(&context.system_prompt, groups.bytes_left)?;
        groups.text("system_prompt", "system", "system", value, Map::new())?;
    }
    for (index, example) in context.few_shot.iter().enumerate() {
        let user = template.text(&example.user, groups.bytes_left)?;
        let assistant = template.text(&example.assistant, groups.bytes_left - user.len())?;
        groups.push(Group::new(
            "few_shot",
            index.to_string(),
            vec![message("user", user), message("assistant", assistant)],
            Map::new(),
        ))?;
    }

    let query = template.text(&context.rag.query, MAX_EXPANDED)?;
    let retrieval = retrieval(&mut groups, &input, query)?;
    for memory in &context.memory {
        groups.text(
            "memory",
            &memory.key,
            "user",
            format!("Memory ({}): {}", memory.key, memory.text),
            Map::from_iter([
                ("version".into(), memory.version.clone().into()),
                (
                    "digest".into(),
                    digest(&Value::String(memory.text.clone()))?.into(),
                ),
            ]),
        )?;
    }
    history::assemble(&context.history, &mut template, &mut groups, input.provider)?;
    let user = template.text(&context.user_prompt, groups.bytes_left)?;
    groups.text("user_prompt", "user", "user", user, Map::new())?;

    let selection = &context.model;
    let tools: Vec<_> = input.raw_context["tools"]
        .as_array()
        .expect("validated tools")
        .iter()
        .map(|tool| json!({"type":"function", "function": tool}))
        .collect();
    let mut transport = json!({
        "model": input.name, "stream": false, "messages": [],
        "options": {
            "temperature": selection.temperature, "top_p": selection.top_p, "seed": selection.seed,
            "num_predict": selection.max_output_tokens, "num_ctx": context.context_window.max_tokens,
        }
    });
    if !tools.is_empty() && input.tool_choice == "auto" {
        transport["tools"] = json!(tools);
    }
    if context.output_schema.is_some() {
        transport["format"] = input.raw_context["output_schema"].clone();
    }

    let mut kept = vec![true; groups.groups.len()];
    let mut dropped = Vec::new();
    let mut message_bytes = groups
        .groups
        .iter()
        .map(|group| group.byte_count - 2)
        .sum::<usize>();
    let mut remaining = groups.groups.len();
    let overhead = canonical(&transport)?.len();
    let report_window = &context.context_window;
    if report_window.truncate == "drop" {
        for dimension in &report_window.drop_order {
            let order: Box<dyn Iterator<Item = usize>> = if dimension == "rag" {
                Box::new((0..groups.groups.len()).rev())
            } else {
                Box::new(0..groups.groups.len())
            };
            for index in order {
                if overhead
                    + message_bytes
                    + remaining.saturating_sub(1)
                    + selection.max_output_tokens
                    <= report_window.max_tokens
                {
                    break;
                }
                let group = &groups.groups[index];
                if kept[index] && group.dimension == dimension {
                    kept[index] = false;
                    remaining -= 1;
                    message_bytes -= group.byte_count - 2;
                    dropped.push(group.report(None));
                }
            }
        }
    }
    let estimated = overhead + message_bytes + remaining.saturating_sub(1);
    if estimated + selection.max_output_tokens > report_window.max_tokens {
        return Err(Error::ContextLimit);
    }

    let dimensions = input
        .raw_context
        .iter()
        .map(|(key, value)| Ok((key.clone(), Value::String(digest(value)?))))
        .collect::<Outcome<Map<_, _>>>()?;
    let mut messages = Vec::new();
    let mut retained = Vec::new();
    let mut parts = Vec::new();
    let mut part_bytes = 0;
    for (group, kept) in groups.groups.iter().zip(kept) {
        let final_index = kept.then_some(messages.len());
        for (offset, message) in group.message().iter().enumerate() {
            let content = &message["content"];
            let items = content
                .as_array()
                .map_or(std::slice::from_ref(content), Vec::as_slice);
            for (index, item) in items.iter().enumerate() {
                let fixture = item.get("type").and_then(Value::as_str) == Some(history::MEDIA);
                let bytes = canonical(item)?;
                let part = json!({
                    "dimension": group.dimension, "key": group.key,
                    "message": final_index.map(|base| base + offset), "offset": offset,
                    "role": message["role"], "part": index,
                    "revision": if fixture { &item["revision"] } else { &dimensions[group.dimension] },
                    "digest": digest_bytes(&bytes), "estimated_tokens": bytes.len(), "selected": kept,
                    "reason": if kept { "included" } else { "context_window" },
                    "transform": if fixture { "identity" } else { "registered-v1" },
                });
                part_bytes += canonical(&part)?.len() + 1;
                if part_bytes > MAX_OUTPUT {
                    return Err(Error::ContextLimit);
                }
                parts.push(part);
            }
        }
        if let Some(position) = final_index {
            retained.push(group.report(Some(position)));
            messages.extend_from_slice(group.message());
        }
    }

    let normalized = json!({
        "model": input.raw_context["model"], "provider": input.provider, "requested_model": input.name,
        "tools": tools, "tool_choice": input.tool_choice, "output_schema": input.raw_context["output_schema"],
        "messages": messages,
    });
    transport["messages"] = messages.into();
    let provenance = json!({
        "boundary": if input.provider == "offline" { "offline_model" } else { "ollama_chat" },
        "fidelity": "complete", "evidence": "bounded_registered_inputs",
        "request_digest": digest(&transport)?, "reads": template.reads, "retained": retained, "dropped": dropped,
        "upstream": input.sources["upstream_origins"], "retrieval": retrieval,
        "token_budget": {"estimator": "canonical_utf8_bytes", "estimated_input": estimated,
                         "reserved_output": selection.max_output_tokens, "limit": report_window.max_tokens},
        "dimensions": dimensions, "parts": parts,
    });
    Ok(
        json!({"format": FORMAT, "ok": true, "normalized": normalized, "transport": transport, "provenance": provenance}),
    )
}
