//! Registered rendering, history, media and wire boundary regressions.

use base64::{Engine, engine::general_purpose::STANDARD};
use contextplay_plan::render::{FORMAT, render, render_json};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

fn input() -> Value {
    json!({
        "format": FORMAT,
        "context": {
            "system_prompt":"", "user_prompt":"Ask {{entry.title}}.", "few_shot":[],
            "rag":{"query":"", "top_k":0, "min_score":0,"chunks":[]},
            "memory":[], "tools":[], "history":[],
            "model":{"id":"model","temperature":0,"top_p":1,"seed":0,"max_output_tokens":32},
            "upstream":{}, "output_schema":null,
            "context_window":{"max_tokens":16384,"truncate":"drop","drop_order":["rag","memory","history","few_shot"]}
        },
        "provider":{"provider":"offline","name":"fixture"},
        "tool_choice":"auto",
        "sources":{"entry":{"title":"Safe input"},"internal":{},"upstream":{},"upstream_origins":{}},
    })
}

fn message(role: &str, content: Value, id: Option<&str>, calls: Value) -> Value {
    json!({"role":role,"name":null,"tool_call_id":id,"tool_calls":calls,"content":content})
}

fn error(value: &Value, code: &str) {
    assert_eq!(
        render(value),
        json!({"format":FORMAT,"ok":false,"code":code})
    );
}

#[test]
fn wire_rejects_nested_duplicate_non_utf8_and_unsafe_integers() {
    let base = input().to_string();
    let bad = [
        base.replace("\"title\":\"Safe input\"", "\"title\":1,\"title\":2")
            .into_bytes(),
        base.replace("\"title\":\"Safe input\"", "\"title\":9007199254740992")
            .into_bytes(),
        base.replace("\"title\":\"Safe input\"", "\"title\":18446744073709551616")
            .into_bytes(),
        base.replace("\"title\":\"Safe input\"", "\"title\":9007199254740992.0")
            .into_bytes(),
        vec![0x22, 0xff, 0x22],
        vec![b' '; 262_145],
    ];
    for bytes in bad {
        assert_eq!(
            render_json(&bytes).unwrap(),
            br#"{"code":"INVALID_INPUT","format":"contextplay-render-v1","ok":false}"#
        );
    }
    let mut trusted = input();
    trusted["sources"]["entry"]["unreferenced"] = json!("a".repeat(300_000));
    assert_eq!(render(&trusted)["ok"], true);
    assert!(
        serde_json::from_slice::<Value>(&render_json(trusted.to_string().as_bytes()).unwrap())
            .is_ok_and(|value| value["code"] == "INVALID_INPUT")
    );
}

#[test]
fn exact_lookups_are_inert_and_reads_follow_utf16_order() {
    let mut doc = input();
    doc["context"]["history"] = json!([message(
        "user",
        json!([{
            "type":"opaque", "\u{e000}":"{{entry.last}}","𐀀":"{{entry.first}}"
        }]),
        None,
        Value::Null
    )]);
    doc["sources"]["entry"]["first"] = json!("{{entry.never_evaluate}}");
    doc["sources"]["entry"]["last"] = json!({"x":1});
    let value = render(&doc);
    assert_eq!(value["ok"], true, "{value}");
    assert_eq!(
        value["provenance"]["reads"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["source"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["entry.first", "entry.last", "entry.title"]
    );
    assert_eq!(
        value["transport"]["messages"][0]["content"][0]["𐀀"],
        "{{entry.never_evaluate}}"
    );
    let emitted = render_json(doc.to_string().as_bytes()).unwrap();
    assert_eq!(emitted, serde_json_canonicalizer::to_vec(&value).unwrap());
    doc["context"]["user_prompt"] = json!("{ {{entry.a}} } }}");
    error(&doc, "INVALID_TEMPLATE");
}

#[test]
fn retrieval_uses_full_casefold_and_python_word_classes() {
    let mut doc = input();
    doc["context"]["rag"] = json!({
        "query":"STRASSE ﬃ Ꭰ Ⅷ", "top_k":2, "min_score":1, "chunks":[
            {"id":"b","document":"d","version":"v","text":"strasse"},
            {"id":"a","document":"d","version":"v","text":"Straße FFI ꭰ ⅷ"},
            {"id":"c","document":"d","version":"v","text":"unrelated"},
        ]
    });
    let result = render(&doc);
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(
        result["provenance"]["retrieval"]["candidates"][0]["id"],
        "a"
    );
    assert_eq!(
        result["provenance"]["retrieval"]["candidates"][0]["score"],
        4
    );
    let retained = &result["provenance"]["retained"][0];
    assert_ne!(retained["digest"], retained["rendered_digest"]);
    assert_eq!(
        result["provenance"]["token_budget"]["estimated_input"],
        serde_json_canonicalizer::to_vec(&result["transport"])
            .unwrap()
            .len()
    );
}

#[test]
fn history_tool_turn_drops_atomically_with_zero_based_part_evidence() {
    let mut doc = input();
    doc["context"]["context_window"]["max_tokens"] = json!(300);
    let assistant = message(
        "assistant",
        json!("x".repeat(200)),
        None,
        json!([{"id":"one"},{"id":"two"}]),
    );
    let two = message("tool", json!("response two"), Some("two"), Value::Null);
    let one = message("tool", json!("response one"), Some("one"), Value::Null);
    doc["context"]["history"] = json!([assistant, two, one]);
    let result = render(&doc);
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(result["transport"]["messages"].as_array().unwrap().len(), 1);
    assert_eq!(result["provenance"]["dropped"].as_array().unwrap().len(), 1);
    assert_eq!(result["provenance"]["dropped"][0]["key"], "0");
    let parts = result["provenance"]["parts"].as_array().unwrap();
    for (offset, part) in parts[..3].iter().enumerate() {
        assert_eq!(part["key"], "0");
        assert_eq!(part["offset"], offset);
        assert_eq!(part["message"], Value::Null);
        assert_eq!(part["reason"], "context_window");
    }
    assert_eq!(parts[3]["message"], 0);
    doc["context"]["history"][2]["tool_call_id"] = json!("two");
    error(&doc, "INVALID_HISTORY");
}

#[test]
fn fixture_bytes_are_verified_before_dropping_and_ollama_rejects_parts() {
    let bytes = b"\x89PNG\r\n\x1a\nfixture";
    let fixture = json!({
        "type":"fixture_media", "media_type":"image/png", "data":STANDARD.encode(bytes),
        "sha256": format!("{:x}", Sha256::digest(bytes)), "revision":"image-rev", "transform":"identity"
    });
    let mut doc = input();
    doc["context"]["history"] = json!([message("user", json!([fixture]), None, Value::Null)]);
    let result = render(&doc);
    assert_eq!(result["ok"], true, "{result}");
    assert_eq!(result["provenance"]["parts"][0]["transform"], "identity");
    assert_eq!(result["provenance"]["parts"][0]["revision"], "image-rev");
    doc["provider"] = json!({"provider":"ollama","name":"fixture:1"});
    error(&doc, "PROVIDER_UNSUPPORTED");
    doc["context"]["history"][0]["content"][0]["data"] = json!("/wAA");
    error(&doc, "INVALID_MEDIA");
}

#[test]
fn sdk_parity_for_ollama_tags_and_history_error_order() {
    let mut doc = input();
    for name in ["fixture", "Llama 3", "x:cloud", "a:b:c", ":1", "a:"] {
        doc["provider"] = json!({"provider":"ollama","name":name});
        error(&doc, "INVALID_INPUT");
    }
    doc["provider"] = json!({"provider":"ollama","name":"qwen2.5:0.5b"});
    assert_eq!(render(&doc)["ok"], true);
    doc = input();
    let image = json!([{"type":"image"}]);
    doc["context"]["history"] = json!([message(
        "user",
        json!([{"type":"image"}, 5]),
        None,
        Value::Null
    )]);
    error(&doc, "INVALID_HISTORY");
    let call = message("assistant", image, None, json!([{"id":"a"}]));
    let reply = message("tool", json!("{{entry.missing}}"), Some("a"), Value::Null);
    doc["context"]["history"] = json!([call, reply]);
    error(&doc, "SOURCE_MISSING");
}

#[test]
fn provider_style_is_one_of_the_registered_values() {
    let mut doc = input();
    for style in ["standard", "compact", "detailed"] {
        doc["provider"]["style"] = json!(style);
        assert_eq!(render(&doc)["ok"], true, "{style}");
    }
    for style in [json!("fancy"), json!(""), Value::Null, json!(3)] {
        doc["provider"]["style"] = style;
        error(&doc, "INVALID_INPUT");
    }
    doc["provider"] = json!({"provider":"other","name":"test:1","style":"fancy"});
    error(&doc, "PROVIDER_UNSUPPORTED");
}

#[test]
fn expansion_limit_and_part_limit_stop_nested_source_amplification() {
    let mut doc = input();
    doc["sources"]["entry"]["huge"] = json!("x".repeat(100_000));
    doc["context"]["history"] = json!([message(
        "user",
        json!([
            {"type":"opaque","part":"{{entry.huge}}".repeat(50)}
        ]),
        None,
        Value::Null
    )]);
    error(&doc, "CONTEXT_LIMIT");
    doc["sources"]["entry"]["parts"] = json!(vec![json!({}); 32_769]);
    doc["context"]["history"][0]["content"] = json!("{{entry.parts}}");
    error(&doc, "CONTEXT_LIMIT");
}
