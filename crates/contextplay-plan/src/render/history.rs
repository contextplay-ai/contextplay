//! Validate complete tool turns and admissible content parts before truncation.

use super::{Error, Group, Groups, Outcome, digest_bytes, input, template::Template, unicode};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Map, Value};
use std::collections::HashSet;

pub(super) const MEDIA: &str = "fixture_media";

pub(super) fn assemble(
    history: &[Value],
    template: &mut Template<'_>,
    groups: &mut Groups,
    provider: &str,
) -> Outcome<()> {
    let mut turns = Vec::new();
    let mut prior_ids = HashSet::new();
    let mut next = 0;
    while let Some(item) = history.get(next) {
        let start = next;
        let item = message(item)?;
        let role = item["role"].as_str().ok_or(Error::InvalidHistory)?;
        if role == "tool" || !item["tool_call_id"].is_null() {
            return Err(Error::InvalidHistory);
        }
        let calls = match &item["tool_calls"] {
            Value::Null => &[][..],
            Value::Array(calls) if role == "assistant" && calls.len() <= 32 => calls.as_slice(),
            _ => return Err(Error::InvalidHistory),
        };
        let mut remaining = HashSet::new();
        for call in calls {
            let id = call
                .as_object()
                .and_then(|call| call.get("id"))
                .and_then(Value::as_str)
                .filter(|id| !id.trim_matches(unicode::space).is_empty())
                .ok_or(Error::InvalidHistory)?;
            if !prior_ids.insert(id) {
                return Err(Error::InvalidHistory);
            }
            remaining.insert(id);
        }
        next += 1;
        while !remaining.is_empty() {
            let reply = message(history.get(next).ok_or(Error::InvalidHistory)?)?;
            let id = reply["tool_call_id"]
                .as_str()
                .ok_or(Error::InvalidHistory)?;
            if reply["role"] != "tool" || !reply["tool_calls"].is_null() || !remaining.remove(id) {
                return Err(Error::InvalidHistory);
            }
            next += 1;
        }
        turns.push(start..next);
    }

    for turn in turns {
        let first = turn.start;
        let mut messages = Vec::new();
        let mut bytes_left = groups.bytes_left;
        let mut parts_left = groups.parts_left;
        // Like both SDKs, resolve every message of the turn before checking its parts.
        for index in turn {
            let item = history[index].as_object().ok_or(Error::InvalidHistory)?;
            let content = template.history(&item["content"], bytes_left, parts_left)?;
            let mut message: Map<_, _> = item
                .iter()
                .filter(|(key, value)| *key != "content" && !value.is_null())
                .map(|(key, value)| (key.clone(), value.clone()))
                .collect();
            message.insert("content".to_owned(), content);
            let value = Value::Object(message);
            bytes_left = bytes_left
                .checked_sub(super::canonical(&value)?.len())
                .ok_or(Error::ContextLimit)?;
            messages.push(value);
        }
        for message in &messages {
            let parts = check_content(&message["content"], provider)?;
            parts_left = parts_left.checked_sub(parts).ok_or(Error::ContextLimit)?;
        }
        groups.push(Group::new(
            "history",
            first.to_string(),
            messages,
            Map::new(),
        ))?;
    }
    Ok(())
}

fn message(value: &Value) -> Outcome<&Map<String, Value>> {
    let item = input::shape(
        value,
        &["role", "content", "name", "tool_call_id", "tool_calls"],
    )
    .map_err(|_| Error::InvalidHistory)?;
    if !item["role"]
        .as_str()
        .is_some_and(|role| matches!(role, "system" | "user" | "assistant" | "tool"))
        || !matches!(item["content"], Value::String(_) | Value::Array(_))
        || !(item["name"].is_null() || item["name"].is_string())
    {
        return Err(Error::InvalidHistory);
    }
    Ok(item)
}

fn check_content(value: &Value, provider: &str) -> Outcome<usize> {
    match value {
        Value::String(_) => Ok(1),
        Value::Array(parts) if !parts.is_empty() && parts.iter().all(Value::is_object) => {
            for part in parts {
                let object = part.as_object().ok_or(Error::InvalidHistory)?;
                match object.get("type").and_then(Value::as_str) {
                    Some("text") if !object.get("text").is_some_and(Value::is_string) => {
                        return Err(Error::InvalidHistory);
                    }
                    Some(MEDIA) => fixture(part)?,
                    Some(
                        "image" | "image_url" | "input_image" | "file" | "input_file" | "audio"
                        | "input_audio" | "video" | "video_url",
                    ) => {
                        return Err(Error::ProviderUnsupported);
                    }
                    _ => (),
                }
            }
            if provider != "offline" {
                return Err(Error::ProviderUnsupported);
            }
            Ok(parts.len())
        }
        _ => Err(Error::InvalidHistory),
    }
}

fn fixture(value: &Value) -> Outcome<()> {
    let invalid = Error::InvalidMedia;
    let object = input::shape(
        value,
        &[
            "type",
            "media_type",
            "data",
            "sha256",
            "revision",
            "transform",
        ],
    )
    .map_err(|_| invalid)?;
    let signature: &[u8] = match object["media_type"].as_str() {
        Some("image/png") => b"\x89PNG\r\n\x1a\n",
        Some("application/pdf") => b"%PDF-",
        _ => return Err(invalid),
    };
    if object["transform"] != "identity"
        || !object["revision"].as_str().is_some_and(|revision| {
            !revision.trim_matches(unicode::space).is_empty() && revision.chars().count() <= 128
        })
    {
        return Err(invalid);
    }
    let encoded = object["data"]
        .as_str()
        .filter(|data| !data.is_empty() && data.len() <= 43_692)
        .ok_or(invalid)?;
    let bytes = STANDARD.decode(encoded).map_err(|_| invalid)?;
    if bytes.len() > 32_768
        || !bytes.starts_with(signature)
        || STANDARD.encode(&bytes) != encoded
        || object["sha256"]
            .as_str()
            .is_none_or(|digest| digest != digest_bytes(&bytes))
    {
        return Err(invalid);
    }
    Ok(())
}
