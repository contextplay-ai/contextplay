//! Verify typed replay decisions and their bounded wire format.

use contextplay_plan::{Action, Error, FORMAT, MAX_DOCUMENT_BYTES, Plan};
use serde_json::{Value, json};
use std::io::Write;
use std::process::{Command, Stdio};

fn fixture(kind: &str) -> Value {
    let input = match kind {
        "captured" => json!({"kind": "captured", "binding": "slides/title", "complete": true}),
        "direct" => json!({"kind": "direct", "binding": "slides/title"}),
        "workflow" => json!({"kind": "workflow", "build": "slides-v1"}),
        _ => unreachable!(),
    };
    json!({
        "format": FORMAT,
        "request": {
            "input": input,
            "patch": {"binding":"slides/title","slot":"title.instruction","expected":"d1","value":"Écrivez un titre court"},
            "max_inferences": 4,
        },
        "environment": {
            "bindings": [{"binding":"slides/title","slot":"title.instruction","current":"d1"}],
            "build": "slides-v1",
            "inert_provider": true,
            "isolated_root": true,
            "root_inferences": 2,
        },
    })
}

fn plan(document: &Value) -> Result<Plan, Error> {
    let request = serde_json::from_value(document["request"].clone()).unwrap();
    let environment = serde_json::from_value(document["environment"].clone()).unwrap();
    contextplay_plan::plan(&request, &environment)
}

#[test]
fn primary_scopes_are_independent_and_comparison_is_optional() {
    for pair in [["direct", "workflow"], ["workflow", "captured"]] {
        for kind in pair {
            let mut document = fixture(kind);
            let decision = plan(&document).unwrap();
            assert_eq!(decision.actions.len(), 1);
            assert!(!decision.actions[0].is_baseline());
            if kind == "workflow" {
                assert!(matches!(decision.actions[0], Action::RunRoot { .. }));
                assert_eq!(decision.inferences, 2);
            } else {
                assert!(matches!(decision.actions[0], Action::InferOne { .. }));
                assert_eq!(decision.inferences, 1);
            }
            document["request"]["compare"] = json!(true);
            let compared = plan(&document).unwrap();
            assert_eq!(compared.actions.len(), 2);
            assert!(compared.actions[0].is_baseline());
            assert_eq!(compared.actions[1], decision.actions[0]);
            assert_eq!(compared.inferences, 2 * decision.inferences);
        }
    }
}

#[test]
fn policy_admission_fails_closed() {
    let cases = [
        (
            "captured",
            "/request/input/complete",
            json!(false),
            Error::MissingInput,
        ),
        (
            "direct",
            "/request/input/binding",
            json!("slides/outline"),
            Error::WrongTarget,
        ),
        (
            "direct",
            "/request/patch/slot",
            json!("other"),
            Error::NotFound,
        ),
        (
            "direct",
            "/request/patch/expected",
            json!("stale"),
            Error::Stale,
        ),
        (
            "direct",
            "/request/patch/expected",
            json!(""),
            Error::InvalidInput,
        ),
        (
            "direct",
            "/environment/inert_provider",
            json!(false),
            Error::EffectRisk,
        ),
        (
            "workflow",
            "/environment/isolated_root",
            json!(false),
            Error::EffectRisk,
        ),
        (
            "workflow",
            "/request/input/build",
            json!("old"),
            Error::WrongBuild,
        ),
        (
            "workflow",
            "/environment/root_inferences",
            json!(0),
            Error::MissingInput,
        ),
        (
            "workflow",
            "/request/max_inferences",
            json!(1),
            Error::BudgetExceeded,
        ),
    ];
    for (kind, path, value, expected) in cases {
        let mut document = fixture(kind);
        *document.pointer_mut(path).unwrap() = value;
        assert_eq!(plan(&document), Err(expected), "{path}");
    }
    let mut ambiguous = fixture("direct");
    let first = ambiguous["environment"]["bindings"][0].clone();
    ambiguous["environment"]["bindings"]
        .as_array_mut()
        .unwrap()
        .push(first);
    assert_eq!(plan(&ambiguous), Err(Error::Ambiguous));

    let mut overflow = fixture("workflow");
    overflow["request"]["compare"] = json!(true);
    overflow["request"]["max_inferences"] = json!(u32::MAX);
    overflow["environment"]["root_inferences"] = json!(u32::MAX);
    assert_eq!(plan(&overflow), Err(Error::BudgetExceeded));
}

fn wire(input: &[u8]) -> Value {
    let mut child = Command::new(env!("CARGO_BIN_EXE_contextplay-plan"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let _ = child.stdin.take().unwrap().write_all(input);
    let result = child.wait_with_output().unwrap();
    assert!(result.status.success());
    serde_json::from_slice(&result.stdout).unwrap()
}

#[test]
fn wire_has_stable_actions_and_rejects_ambiguous_documents() {
    let direct = fixture("direct");
    assert_eq!(
        wire(direct.to_string().as_bytes()),
        json!({"format": FORMAT, "ok": true, "inferences": 1,
               "actions": [{"kind":"infer_one","patch":direct["request"]["patch"]}]}),
    );
    let invalid = json!({"format":FORMAT,"ok":false,"code":"INVALID_INPUT"});
    let mut wrong_version = direct.clone();
    wrong_version["format"] = json!("contextplay-plan-v2");
    assert_eq!(wire(wrong_version.to_string().as_bytes()), invalid);
    let duplicate = direct.to_string().replace(
        "\"max_inferences\":4",
        "\"max_inferences\":4,\"max_inferences\":5",
    );
    assert_eq!(wire(duplicate.as_bytes()), invalid);
    let extra_field = direct
        .to_string()
        .replace("\"kind\":\"direct\"", "\"kind\":\"direct\",\"extra\":true");
    assert_eq!(wire(extra_field.as_bytes()), invalid);
    assert_eq!(wire(&vec![b' '; MAX_DOCUMENT_BYTES as usize + 1]), invalid);
    assert_eq!(wire(&[0xff, 0xfe]), invalid);
}

#[test]
fn shared_host_goldens() {
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("../../../sdk/fixtures/planner.json")).unwrap();
    for case in cases {
        let document = case["raw"]
            .as_str()
            .map_or_else(|| case["input"].to_string(), str::to_owned);
        assert_eq!(
            wire(document.as_bytes()),
            case["expected"],
            "{}",
            case["name"]
        );
    }
}

#[test]
fn registered_actions_distinguish_one_occurrence_from_a_root_arm() {
    use contextplay_plan::registered::{Action, Binding, Occurrence, decide};

    let binding = |call: &str, visits| Binding {
        agent: "writer".into(),
        call: call.into(),
        visits,
    };
    let bindings = [binding("draft", 1), binding("edit", 2)];
    let prompt = Action::InferOne {
        occurrence: Occurrence {
            agent: "writer".into(),
            call: "edit".into(),
            visit: 2,
        },
    };
    let isolated = decide(prompt.clone(), &bindings, false, 1).unwrap();
    assert_eq!(isolated.arm_inferences, 1);
    assert_eq!(isolated.total_inferences, 1);
    assert_eq!(
        decide(prompt, &bindings, true, 1),
        Err(Error::BudgetExceeded)
    );

    let root = decide(Action::RunRoot, &bindings, true, 6).unwrap();
    assert_eq!(root.arm_inferences, 3);
    assert_eq!(root.total_inferences, 6);
    assert!(root.verifies(root.occurrences.iter().cloned().rev()));
    assert!(!root.verifies(root.occurrences.iter().skip(1).cloned()));
    let extra = root.occurrences.first().unwrap().clone();
    assert!(!root.verifies(root.occurrences.iter().cloned().chain([extra])));
    assert_eq!(
        decide(Action::RunRoot, &bindings, true, 5),
        Err(Error::BudgetExceeded)
    );
}
