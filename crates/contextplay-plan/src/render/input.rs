//! Strict renderer wire decoding and normalized context checks.

use super::{Error, Outcome};
use serde::{
    Deserialize, Deserializer,
    de::{Error as _, MapAccess, SeqAccess, Visitor},
};
use serde_json::{Map, Value};
use std::{collections::HashSet, fmt};

pub(super) const DIMENSIONS: [&str; 11] = [
    "system_prompt",
    "user_prompt",
    "few_shot",
    "rag",
    "memory",
    "tools",
    "history",
    "model",
    "upstream",
    "output_schema",
    "context_window",
];

const SAFE_INTEGER: u64 = (1 << 53) - 1;

struct StrictValue(Value);

impl<'de> Deserialize<'de> for StrictValue {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        struct Json;
        impl<'de> Visitor<'de> for Json {
            type Value = StrictValue;

            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("JSON with unique object keys and interoperable numbers")
            }

            fn visit_bool<E: serde::de::Error>(self, value: bool) -> Result<Self::Value, E> {
                Ok(StrictValue(value.into()))
            }

            fn visit_i64<E: serde::de::Error>(self, value: i64) -> Result<Self::Value, E> {
                if value.unsigned_abs() > SAFE_INTEGER {
                    return Err(E::custom("integer exceeds interoperable range"));
                }
                Ok(StrictValue(value.into()))
            }

            fn visit_u64<E: serde::de::Error>(self, value: u64) -> Result<Self::Value, E> {
                if value > SAFE_INTEGER {
                    return Err(E::custom("integer exceeds interoperable range"));
                }
                Ok(StrictValue(value.into()))
            }

            fn visit_f64<E: serde::de::Error>(self, value: f64) -> Result<Self::Value, E> {
                if unsafe_integral_float(value) {
                    return Err(E::custom("integer exceeds interoperable range"));
                }
                serde_json::Number::from_f64(value)
                    .map(|number| StrictValue(number.into()))
                    .ok_or_else(|| E::custom("nonfinite number"))
            }

            fn visit_str<E: serde::de::Error>(self, value: &str) -> Result<Self::Value, E> {
                Ok(StrictValue(value.into()))
            }

            fn visit_string<E: serde::de::Error>(self, value: String) -> Result<Self::Value, E> {
                Ok(StrictValue(value.into()))
            }

            fn visit_unit<E: serde::de::Error>(self) -> Result<Self::Value, E> {
                Ok(StrictValue(Value::Null))
            }

            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut sequence: A,
            ) -> Result<Self::Value, A::Error> {
                let mut values = Vec::new();
                while let Some(StrictValue(value)) = sequence.next_element()? {
                    values.push(value);
                }
                Ok(StrictValue(Value::Array(values)))
            }

            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut object = Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    if object.contains_key(&key) {
                        return Err(A::Error::custom("duplicate object key"));
                    }
                    object.insert(key, map.next_value::<StrictValue>()?.0);
                }
                Ok(StrictValue(Value::Object(object)))
            }
        }
        deserializer.deserialize_any(Json)
    }
}

pub(super) fn decode(bytes: &[u8]) -> Outcome<Value> {
    if bytes.len() as u64 > crate::MAX_DOCUMENT_BYTES || std::str::from_utf8(bytes).is_err() {
        return Err(Error::InvalidInput);
    }
    decode_unique(bytes).map_err(|_| Error::InvalidInput)
}

/// Parse UTF-8 JSON with unique keys and interoperable numbers after the host limits its size.
pub fn decode_unique(bytes: &[u8]) -> Result<Value, serde_json::Error> {
    serde_json::from_slice::<StrictValue>(bytes).map(|value| value.0)
}

fn unsafe_integral_float(value: f64) -> bool {
    value.abs() > SAFE_INTEGER as f64 && value.fract() == 0.0
}

fn validate_json(value: &Value, depth: usize) -> Outcome<()> {
    if depth > 120 {
        return Err(Error::InvalidInput);
    }
    match value {
        Value::Array(values) => {
            for child in values {
                validate_json(child, depth + 1)?;
            }
        }
        Value::Object(object) => {
            for child in object.values() {
                validate_json(child, depth + 1)?;
            }
        }
        Value::Number(number)
            if number.as_u64().is_some_and(|n| n > SAFE_INTEGER)
                || number
                    .as_i64()
                    .is_some_and(|n| n.unsigned_abs() > SAFE_INTEGER)
                || number.as_f64().is_some_and(unsafe_integral_float) =>
        {
            return Err(Error::InvalidInput);
        }
        _ => (),
    }
    Ok(())
}

pub(super) fn shape<'a>(value: &'a Value, keys: &[&str]) -> Outcome<&'a Map<String, Value>> {
    value
        .as_object()
        .filter(|object| {
            object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
        })
        .ok_or(Error::InvalidInput)
}

pub(super) struct Input<'a> {
    pub context: Context,
    pub raw_context: &'a Map<String, Value>,
    pub provider: &'a str,
    pub name: &'a str,
    pub tool_choice: &'a str,
    pub sources: &'a Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Context {
    pub system_prompt: String,
    pub user_prompt: String,
    pub few_shot: Vec<Example>,
    pub rag: Rag,
    pub memory: Vec<Memory>,
    pub tools: Vec<Tool>,
    pub history: Vec<Value>,
    pub model: Model,
    #[serde(rename = "upstream")]
    _upstream: Map<String, Value>,
    pub output_schema: Option<Map<String, Value>>,
    pub context_window: Window,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Example {
    pub user: String,
    pub assistant: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Rag {
    pub query: String,
    pub top_k: usize,
    pub min_score: usize,
    pub chunks: Vec<Chunk>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Chunk {
    pub id: String,
    pub document: String,
    pub version: String,
    pub text: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Memory {
    pub key: String,
    pub version: String,
    pub text: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Tool {
    pub name: String,
    #[serde(rename = "description")]
    _description: String,
    pub parameters: Map<String, Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Model {
    pub id: String,
    pub temperature: f64,
    pub top_p: f64,
    pub seed: u32,
    pub max_output_tokens: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Window {
    pub max_tokens: usize,
    pub truncate: String,
    pub drop_order: Vec<String>,
}

fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value.as_bytes()[0].is_ascii_alphabetic()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

/// The SDKs' local Ollama tag policy: `model:tag`, without cloud routing.
fn local_tag(name: &str) -> bool {
    let part = |value: &str| {
        value
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
            && value
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-'))
    };
    name.split_once(':')
        .is_some_and(|(model, tag)| part(model) && part(tag))
        && !name.to_ascii_lowercase().contains("cloud")
}

fn unique<'a>(ids: impl Iterator<Item = &'a str>) -> bool {
    let mut seen = HashSet::new();
    ids.into_iter().all(|id| identifier(id) && seen.insert(id))
}

fn version(value: &str) -> bool {
    (1..=128).contains(&value.chars().count())
}

fn descriptor(value: &Value) -> bool {
    match value {
        Value::Object(object) => schema(object),
        Value::Array(values) => values.iter().all(descriptor),
        _ => true,
    }
}

fn schema(object: &Map<String, Value>) -> bool {
    object.iter().all(|(key, value)| {
        !matches!(key.as_str(), "$ref" | "$dynamicRef" | "$recursiveRef") && descriptor(value)
    })
}

impl Context {
    fn validate(&self) -> Outcome<()> {
        if self.system_prompt.chars().count() > 24_000
            || self.user_prompt.chars().count() > 24_000
            || self.few_shot.len() > 32
            || self.rag.top_k > 32
            || self.rag.chunks.len() > 256
            || self.memory.len() > 32
            || self.tools.len() > 32
            || self.history.len() > 128
            || !identifier(&self.model.id)
            || !(0.0..=2.0).contains(&self.model.temperature)
            || !(0.0 < self.model.top_p && self.model.top_p <= 1.0)
            || self.model.seed > i32::MAX as u32
            || !(1..=4096).contains(&self.model.max_output_tokens)
            || !(128..=131_072).contains(&self.context_window.max_tokens)
            || !matches!(self.context_window.truncate.as_str(), "drop" | "reject")
            || self.context_window.drop_order.len() > 4
            || self
                .context_window
                .drop_order
                .iter()
                .any(|key| !matches!(key.as_str(), "rag" | "memory" | "history" | "few_shot"))
            || !unique(self.rag.chunks.iter().map(|chunk| chunk.id.as_str()))
            || !self.rag.chunks.iter().all(|chunk| {
                identifier(&chunk.document)
                    && version(&chunk.version)
                    && chunk.text.chars().count() <= 24_000
            })
            || !unique(self.memory.iter().map(|item| item.key.as_str()))
            || !self
                .memory
                .iter()
                .all(|item| version(&item.version) && item.text.chars().count() <= 24_000)
            || !unique(self.tools.iter().map(|tool| tool.name.as_str()))
            || !self.tools.iter().all(|tool| schema(&tool.parameters))
            || !self.output_schema.as_ref().is_none_or(schema)
        {
            return Err(Error::InvalidInput);
        }
        Ok(())
    }
}

pub(super) fn validate(document: &Value) -> Outcome<Input<'_>> {
    validate_json(document, 0)?;
    let root = shape(
        document,
        &["format", "context", "provider", "tool_choice", "sources"],
    )?;
    if root["format"] != super::FORMAT {
        return Err(Error::InvalidInput);
    }

    let provider = root["provider"].as_object().ok_or(Error::InvalidInput)?;
    if !provider
        .keys()
        .all(|key| matches!(key.as_str(), "provider" | "name" | "style"))
    {
        return Err(Error::InvalidInput);
    }
    let kind = provider
        .get("provider")
        .and_then(Value::as_str)
        .ok_or(Error::InvalidInput)?;
    if !matches!(kind, "offline" | "ollama") {
        return Err(Error::ProviderUnsupported);
    }
    if provider
        .get("style")
        .is_some_and(|style| !matches!(style.as_str(), Some("standard" | "compact" | "detailed")))
    {
        return Err(Error::InvalidInput);
    }
    let name = provider
        .get("name")
        .and_then(Value::as_str)
        .filter(|name| (1..=128).contains(&name.chars().count()))
        .filter(|name| kind != "ollama" || local_tag(name))
        .ok_or(Error::InvalidInput)?;
    let tool_choice = root["tool_choice"]
        .as_str()
        .filter(|choice| matches!(*choice, "auto" | "none"))
        .ok_or(Error::InvalidInput)?;

    let sources = shape(
        &root["sources"],
        &["entry", "upstream", "upstream_origins", "internal"],
    )?;
    if !sources.values().all(Value::is_object)
        || !sources["upstream_origins"]
            .as_object()
            .unwrap()
            .values()
            .all(Value::is_string)
    {
        return Err(Error::InvalidInput);
    }
    let raw_context = shape(&root["context"], &DIMENSIONS)?;
    // Every normalized context key is present, including nullable output_schema.
    let context: Context =
        serde_json::from_value(root["context"].clone()).map_err(|_| Error::InvalidInput)?;
    context.validate()?;
    Ok(Input {
        context,
        raw_context,
        provider: kind,
        name,
        tool_choice,
        sources: &root["sources"],
    })
}
