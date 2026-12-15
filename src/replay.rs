//! Replay planning and execution against one immutable studio pin.
use crate::{Error, Result, core::*};
use contextplay_plan as planner;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    io::{Read, Write},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use uuid::Uuid;
use wait_timeout::ChildExt;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub scope: String,
    pub instruction: Option<String>,
    pub include_audience: Option<bool>,
    pub invocation_id: Option<String>,
    pub inputs: Option<Value>,
    pub entry: Option<Entry>,
    pub target: Option<String>,
    pub target_visit: Option<usize>,
    pub draft_id: Option<String>,
    pub revision: Option<String>,
    pub expected_plan_digest: Option<String>,
    pub expected_slot_hash: Option<String>,
    #[serde(default)]
    pub compare: bool,
}

pub struct Prepared {
    pub scope: String,
    pub baseline: Bundle,
    pub candidate: Bundle,
    pub original: Value,
    pub request: Value,
    pub entry: Option<Entry>,
    pub inputs: Value,
    pub snapshot: Value,
    pub plan: Value,
    target_visit: Option<usize>,
    decision: Option<planner::Plan>,
}

impl Prepared {
    pub fn new(
        config: &Config,
        input: Input,
        snapshot: Value,
        baseline: Bundle,
        candidate: Bundle,
    ) -> Result<Self> {
        let scope = input.scope;
        if !matches!(
            scope.as_str(),
            "inspect" | "call" | "prompt" | "rebuild" | "node" | "branch" | "workflow"
        ) {
            return Err(Error::new(
                "UNSUPPORTED_SCOPE",
                "Choose inspect, call, prompt, rebuild, node, branch, or workflow",
            ));
        }
        if input
            .target
            .as_deref()
            .is_some_and(|target| target != TARGET)
        {
            return Err(Error::new(
                "UNKNOWN_BINDING",
                "Select the exact slides/title#title.instruction binding",
            ));
        }
        if input
            .target_visit
            .is_some_and(|visit| scope != "workflow" || !(1..=MAX_TITLE_VISITS).contains(&visit))
        {
            return Err(Error::new(
                "INVALID_INPUT",
                "Select a title visit between one and eight for workflow scope",
            ));
        }
        if scope == "inspect" && (input.compare || input.expected_slot_hash.is_some()) {
            return Err(Error::new(
                "INVALID_INPUT",
                "Inspect has no fresh inference or edit to validate",
            ));
        }
        if scope == "workflow" && (input.invocation_id.is_some() || input.inputs.is_some())
            || scope != "workflow" && input.entry.is_some()
            || input.invocation_id.is_some() && input.inputs.is_some()
        {
            return Err(Error::new(
                "INVALID_INPUT",
                "Supply fresh entry input for workflow or one source of invocation input",
            ));
        }
        if scope == "call" && candidate.title.include_audience != baseline.title.include_audience {
            return Err(Error::new(
                "REBUILD_REQUIRED",
                "Change context settings using rebuild or the high-level prompt action",
            ));
        }
        let entry = input.entry;
        let explicit_inputs = input.inputs.is_some();
        let inputs = input.inputs.unwrap_or_else(|| snapshot["inputs"].clone());
        if explicit_inputs || matches!(scope.as_str(), "node" | "branch") {
            let Some(fields) = inputs.as_object() else {
                return Err(Error::new(
                    "FIXTURE_MISS",
                    "Supply the approved title inputs",
                ));
            };
            if fields.len() != 2
                || fields
                    .keys()
                    .any(|field| !matches!(field.as_str(), "topic" | "audience"))
            {
                return Err(Error::new(
                    "INVALID_INPUT",
                    "Title inputs contain only topic and audience",
                ));
            }
            for (field, limit) in [("topic", 256), ("audience", 128)] {
                let text = fields[field].as_str().ok_or_else(|| {
                    Error::new("FIXTURE_MISS", format!("Supply the approved {field} input"))
                })?;
                bounded(text, limit)?;
            }
        }
        let (original, request, calls) = match scope.as_str() {
            "inspect" => {
                if snapshot.is_null() {
                    return Err(Error::new(
                        "INVALID_INPUT",
                        "Choose a recorded invocation to inspect",
                    ));
                }
                (snapshot["request"].clone(), snapshot["request"].clone(), 0)
            }
            "workflow" => {
                let entry = entry.as_ref().ok_or_else(|| {
                    Error::new("INVALID_INPUT", "Full workflow requires fresh entry input")
                })?;
                entry.validate()?;
                let requests = if entry.skip_title {
                    (Value::Null, Value::Null)
                } else {
                    (
                        render(&baseline, "title", &entry.inputs())?,
                        render(&candidate, "title", &entry.inputs())?,
                    )
                };
                (requests.0, requests.1, entry.inferences())
            }
            _ => {
                let context_changed =
                    candidate.title.include_audience != baseline.title.include_audience;
                if snapshot.is_null() && !matches!(scope.as_str(), "prompt" | "call") {
                    return Err(Error::new(
                        "FIXTURE_MISS",
                        "Choose an approved saved invocation",
                    ));
                }
                let original = if snapshot.is_null() {
                    render(&baseline, "title", &inputs)?
                } else {
                    editable_request(&snapshot)?
                };
                let rebuild = !matches!(scope.as_str(), "call" | "prompt") || context_changed;
                // High-level prompt replay verifies complete recorded inputs when present, while
                // low-level call replay can operate from the verified provider request alone.
                if rebuild || (scope == "prompt" && !inputs.is_null()) {
                    verify_reconstruction(&inputs, &baseline, &original)?;
                }
                let request = if rebuild {
                    render(&candidate, "title", &inputs)?
                } else {
                    let mut request = original.clone();
                    *request.pointer_mut(POINTER).expect("verified slot") =
                        json!(candidate.title.instruction);
                    request
                };
                (original, request, 1)
            }
        };
        let decision = plan_scope(
            &scope,
            &snapshot,
            &original,
            (&baseline, &candidate),
            input.expected_slot_hash.as_deref(),
            input.compare,
            (calls, config.worker.max_inferences),
        )?;
        let inferences = decision.as_ref().map_or_else(
            || calls * if input.compare { 2 } else { 1 },
            |plan| plan.inferences as usize,
        );
        if inferences > config.worker.max_inferences {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "Reduce the number of variants or visits",
            ));
        }
        let max_attempts_per_visit = if matches!(scope.as_str(), "workflow" | "node" | "branch") {
            config.worker.slides_max_attempts
        } else {
            1
        };
        let mut plan = json!({
            "scope":scope,"target":TARGET,"compare":input.compare,
            "inferences":inferences,"max_attempts":inferences * max_attempts_per_visit,
            "fixture_reads":0,"tool_executions":0,"live_writes":0,
            "provider":MODEL,"cost_ceiling_usd":0,"timeout_ms":config.worker.timeout_ms,
            "fidelity": if scope == "workflow" || snapshot.is_null() { json!("approved_fixture") } else { snapshot["fidelity"].clone() },
            "changes":changes(&original,&request),"revision":digest(&baseline),"candidate_revision":digest(&candidate),
            "entry":entry,"invocation_id":snapshot["id"],"blockers":[],
        });
        if let Some(visit) = input.target_visit {
            plan["target_visit"] = json!(visit);
        }
        Ok(Self {
            scope,
            baseline,
            candidate,
            original,
            request,
            entry,
            inputs,
            snapshot,
            plan,
            target_visit: input.target_visit,
            decision,
        })
    }

    pub fn execute(&self, config: &Config, deadline: u64, build: Option<&str>) -> Result<Value> {
        let (baseline, candidate) = match self.decision.as_ref() {
            Some(plan) => {
                let (candidate, baseline) = plan.actions.split_last().ok_or_else(|| {
                    Error::new("INVALID_INPUT", "The replay decision has no candidate arm")
                })?;
                let baseline = baseline
                    .first()
                    .map(|arm| self.arm(config, deadline, build, arm.is_baseline(), arm.into()))
                    .transpose()?;
                let candidate = self.arm(
                    config,
                    deadline,
                    build,
                    candidate.is_baseline(),
                    candidate.into(),
                )?;
                (baseline, candidate)
            }
            None => {
                let mode = match self.scope.as_str() {
                    "inspect" => ArmMode::Inspect,
                    "rebuild" => ArmMode::Infer,
                    _ => ArmMode::Worker,
                };
                let baseline = (self.plan["compare"] == true)
                    .then(|| self.arm(config, deadline, build, true, mode))
                    .transpose()?;
                let candidate = self.arm(config, deadline, build, false, mode)?;
                (baseline, candidate)
            }
        };
        let mut report = json!({"id":Uuid::new_v4(),"scope":self.scope,"status":"completed","candidate":candidate,"plan":self.plan});
        if let Some(baseline) = baseline {
            report["first_divergence"] = json!(first_divergence(&baseline, &candidate));
            report["baseline"] = baseline;
        }
        Ok(report)
    }

    fn arm(
        &self,
        config: &Config,
        deadline: u64,
        build: Option<&str>,
        use_baseline: bool,
        mode: ArmMode,
    ) -> Result<Value> {
        let (bundle, request) = if use_baseline {
            (&self.baseline, &self.original)
        } else {
            (&self.candidate, &self.request)
        };
        let release = if self.scope == "inspect" {
            self.snapshot["pin"]
                .as_str()
                .or_else(|| self.snapshot["release"].as_str())
                .unwrap_or_default()
                .to_owned()
        } else {
            digest(&self.baseline)
        };
        let effective = if self.scope == "inspect" {
            self.snapshot["release"]
                .as_str()
                .unwrap_or_default()
                .to_owned()
        } else {
            digest(bundle)
        };
        let started = Instant::now();
        let run_id = Uuid::new_v4().to_string();
        let mut arm = match mode {
            ArmMode::Inspect => json!({
                "status":"recorded","visited":false,"result":self.snapshot["response"],
                "calls":[self.snapshot],"trace":[],"counts":{"model":0,"fixture_read":0,"tool":0,"write":0},
            }),
            ArmMode::Infer => {
                check_expiry(deadline)?;
                let response = infer("title", request)?;
                json!({
                    "status":"success","visited":true,"visits":1,"target_attempts":1,"result":response,
                    "calls":[{"step":"title","path":PATH,"visit":1,"turn":1,"attempt":1,"targeted":true,
                        "status":"complete","dispatch":"dispatched","release":effective,
                        "inputs":self.inputs,"request":request,"response":response}],
                    "trace":["title"],"counts":{"model":1,"fixture_read":0,"tool":0,"write":0},
                })
            }
            ArmMode::Worker => {
                let output = worker(
                    config,
                    deadline,
                    build,
                    &json!({
                        "format":1,"scope":self.scope,"run_id":run_id,"target":TARGET,
                        "release":release,"effective":effective,"baseline_bundle":self.baseline,
                        "bundle":bundle,"entry":self.entry,"target_visit":self.target_visit,
                        "max_attempts":config.worker.slides_max_attempts,
                        "inputs":self.inputs,"layout_limit":config.layout_limit,
                    }),
                )?;
                self.verify_worker(config, bundle, output)?
            }
        };
        if self.scope != "inspect" {
            let calls = arm["calls"].as_array_mut().expect("validated");
            let mut parent: Option<String> = None;
            for call in calls {
                let title = call["step"] == "title";
                let id = Uuid::new_v4().to_string();
                call["id"] = json!(id);
                call["format"] = json!(1);
                call["run_id"] = json!(run_id);
                call["parents"] = json!(parent.iter().collect::<Vec<_>>());
                call["pin"] = json!(release);
                call["fidelity"] = json!("exact");
                call["boundary"] = json!("local_provider");
                call["fixture_policy"] = json!("synthetic-v1");
                call["request_hash"] = json!(digest(&call["request"]));
                call["slots"] = if title {
                    slots(&call["request"])
                } else {
                    json!([])
                };
                call["reads"] = if !title {
                    json!([{"source":"entry.brief","value":call["inputs"]["brief"]}])
                } else if call["inputs"].is_null() {
                    json!([])
                } else {
                    let (topic, audience) = if self.scope == "workflow" {
                        ("outline.topic", "entry.audience")
                    } else if self.snapshot.is_null() {
                        ("input.topic", "input.audience")
                    } else {
                        ("recorded.input.topic", "recorded.input.audience")
                    };
                    let mut reads = vec![json!({"source":topic,"value":call["inputs"]["topic"]})];
                    if request_has_audience(&call["request"]) {
                        reads.push(json!({"source":audience,"value":call["inputs"]["audience"]}));
                    }
                    json!(reads)
                };
                if let Some(entry) = self.entry.as_ref() {
                    call["entry"] = json!(entry);
                }
                if call["dispatch"] == "dispatched" {
                    parent = Some(id);
                }
            }
        }
        arm["scope"] = json!(self.scope);
        arm["release"] = json!(release);
        arm["effective"] = json!(effective);
        arm["revision"] = json!(effective);
        arm["target"] = json!(TARGET);
        if let Some(visit) = self.target_visit {
            arm["target_visit"] = json!(visit);
        }
        arm["run_id"] = json!(run_id);
        arm["latency_ms"] = json!(started.elapsed().as_secs_f64() * 1000.);
        arm["cost_usd"] = json!(0);
        Ok(arm)
    }

    fn verify_worker(&self, config: &Config, bundle: &Bundle, output: Value) -> Result<Value> {
        let failure = || {
            Error::new(
                "WORKER_ERROR",
                "Native result violated the planned synthetic workflow",
            )
        };
        let calls = output["calls"].as_array().ok_or_else(failure)?;
        let outline = self
            .entry
            .as_ref()
            .map(|entry| ("outline", "slides/outline", 1, json!({"brief":entry.brief})));
        let (title_count, title_inputs) =
            self.entry
                .as_ref()
                .map_or((1, self.inputs.clone()), |entry| {
                    (
                        if entry.skip_title {
                            0
                        } else {
                            entry.title_visits
                        },
                        entry.inputs(),
                    )
                });
        let expected = outline
            .into_iter()
            .chain((1..=title_count).map(|visit| ("title", PATH, visit, title_inputs.clone())));
        let model_count = title_count + usize::from(self.entry.is_some());
        let max_attempts = config.worker.slides_max_attempts;
        if calls.len() > model_count * max_attempts {
            return Err(failure());
        }
        let mut remaining = calls.iter();
        let mut trace = Vec::new();
        let mut visits = 0;
        let mut target_attempts = 0;
        let mut title = None;
        let base_digest = digest(&self.baseline);
        let edited_digest = digest(bundle);
        for (turn, (step, path, visit, inputs)) in expected.enumerate() {
            let targeted = step == "title" && self.target_visit.is_none_or(|n| n == visit);
            visits += usize::from(targeted);
            let (recipe, release) = if targeted {
                (bundle, &edited_digest)
            } else {
                (&self.baseline, &base_digest)
            };
            let request = render(recipe, step, &inputs)?;
            let text = infer(step, &request)?;
            let mut completed = false;
            for attempt in 1..=max_attempts {
                let call = remaining.next().ok_or_else(failure)?;
                completed = call["dispatch"] == "dispatched";
                let (status, dispatch, response) = if completed {
                    ("complete", "dispatched", json!(text))
                } else {
                    ("error", "not_dispatched", Value::Null)
                };
                if *call
                    != json!({
                        "step":step,"path":path,"visit":visit,"turn":turn + 1,"attempt":attempt,
                        "targeted":targeted,"status":status,"dispatch":dispatch,"release":release,
                        "inputs":inputs,"request":request,"response":response,
                    })
                {
                    return Err(failure());
                }
                target_attempts += usize::from(targeted);
                if completed {
                    break;
                }
            }
            if !completed {
                return Err(failure());
            }
            trace.push(step);
            if step == "title" {
                title = Some(text);
            }
        }
        let result = match title {
            None => Value::Null,
            Some(title) if self.scope == "node" => json!(title),
            Some(title) => {
                trace.push("layout");
                layout(&title, config.layout_limit)
            }
        };
        let reached = visits != 0;
        if remaining.next().is_some()
            || output
                != json!({
                    "status":if reached { "success" } else { "target_not_reached" },
                    "visited":reached,"visits":visits,"target_attempts":target_attempts,
                    "result":result,"calls":calls,"trace":trace,
                    "counts":{"model":model_count,"tool":0,"write":0,"fixture_read":0},
                })
        {
            return Err(failure());
        }
        Ok(output)
    }
}

#[derive(Clone, Copy)]
enum ArmMode {
    Inspect,
    Infer,
    Worker,
}

impl From<&planner::Action> for ArmMode {
    fn from(action: &planner::Action) -> Self {
        match action {
            planner::Action::InferOne { .. } => Self::Infer,
            planner::Action::RunRoot { .. } => Self::Worker,
        }
    }
}

/// Admit the two primary actions and exact request replay using the pure planner.
fn plan_scope(
    scope: &str,
    snapshot: &Value,
    original: &Value,
    (baseline, candidate): (&Bundle, &Bundle),
    expected_hash: Option<&str>,
    compare: bool,
    (calls, max_inferences): (usize, usize),
) -> Result<Option<planner::Plan>> {
    // The built-in offline worker has a closed set of nodes and staged effects.
    // This identifies that registered root contract. Worker binaries are verified separately.
    const BUILD: &str = "slides-native-v1";
    let current = original
        .pointer(POINTER)
        .map_or_else(|| digest(&baseline.title.instruction), digest);
    if expected_hash.is_some_and(|hash| {
        hash.len() != 64
            || !hash
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
    }) {
        return Err(Error::new(
            "INVALID_SLOT",
            "Supply a lowercase SHA-256 slot hash",
        ));
    }
    let input = match scope {
        "workflow" => planner::Input::Workflow {
            build: BUILD.into(),
        },
        "call" | "prompt" if snapshot.is_null() => planner::Input::Direct {
            binding: PATH.into(),
        },
        "call" | "prompt" => planner::Input::Captured {
            binding: PATH.into(),
            // editable_request verified the exact materialized request and slot.
            complete: true,
        },
        _ => {
            if expected_hash.is_some_and(|hash| hash != current) {
                return Err(stale_slot());
            }
            return Ok(None);
        }
    };
    let request = planner::Request {
        input,
        patch: planner::Patch {
            binding: PATH.into(),
            slot: SLOT.into(),
            expected: expected_hash.unwrap_or(&current).to_owned(),
            value: candidate.title.instruction.clone(),
        },
        compare,
        // Planned Slides invocations are bounded by the validated title visit count.
        max_inferences: u32::try_from(max_inferences).unwrap_or(u32::MAX),
    };
    let environment = planner::Environment {
        bindings: vec![planner::Binding {
            binding: PATH.into(),
            slot: SLOT.into(),
            current,
        }],
        build: BUILD.into(),
        inert_provider: true,
        isolated_root: true,
        root_inferences: u32::try_from(calls).unwrap_or(u32::MAX),
    };
    planner::plan(&request, &environment)
        .map(Some)
        .map_err(|error| match error {
            planner::Error::BudgetExceeded => {
                Error::new("BUDGET_EXCEEDED", "Reduce the number of variants or visits")
            }
            planner::Error::Stale => stale_slot(),
            _ => Error::new("INVALID_INPUT", "The replay scope could not be planned"),
        })
}

fn stale_slot() -> Error {
    Error::new(
        "STALE_SLOT",
        "The selected slot changed since the draft was prepared",
    )
}

fn request_has_audience(request: &Value) -> bool {
    request["messages"]
        .as_array()
        .is_some_and(|messages| messages.len() == 3)
}

fn editable_request(snapshot: &Value) -> Result<Value> {
    if snapshot["path"] != PATH || snapshot["step"] != "title" {
        return Err(Error::new(
            "UNKNOWN_BINDING",
            "This invocation does not contain the selected title binding",
        ));
    }
    let request = &snapshot["request"];
    if snapshot["fidelity"] != "exact"
        || snapshot["dispatch"] == "not_dispatched"
        || request.is_null()
        || snapshot["request_hash"] != digest(request)
    {
        return Err(Error::new(
            "INCOMPLETE_SNAPSHOT",
            "Capture the complete authorized request and its digest",
        ));
    }
    if snapshot["slots"] != slots(request)
        || request.pointer(POINTER).and_then(Value::as_str).is_none()
    {
        return Err(Error::new(
            "INVALID_SLOT",
            "The title instruction slot and its original digest must match",
        ));
    }
    validate_request("title", request)?;
    Ok(request.clone())
}

fn verify_reconstruction(inputs: &Value, baseline: &Bundle, original: &Value) -> Result<()> {
    if render(baseline, "title", inputs)? != *original {
        return Err(Error::new(
            "RECONSTRUCTION_MISMATCH",
            "The pinned renderer did not reproduce the saved request",
        ));
    }
    Ok(())
}

fn first_divergence(baseline: &Value, candidate: &Value) -> Option<String> {
    fn dispatched(arm: &Value) -> Option<Vec<&Value>> {
        Some(
            arm["calls"]
                .as_array()?
                .iter()
                .filter(|call| call["dispatch"] == "dispatched")
                .collect(),
        )
    }
    let left = dispatched(baseline)?;
    let right = dispatched(candidate)?;
    for (a, b) in left.iter().zip(&right) {
        if ["step", "request", "response"]
            .iter()
            .any(|field| a[*field] != b[*field])
        {
            return a["step"].as_str().map(str::to_owned);
        }
    }
    if left.len() != right.len() {
        return left
            .get(right.len())
            .or_else(|| right.get(left.len()))
            .and_then(|call| call["step"].as_str())
            .map(str::to_owned);
    }
    (baseline["result"] != candidate["result"]).then(|| "layout".to_owned())
}
// The publication check alone cannot prevent an expired second arm from starting.
fn check_expiry(deadline: u64) -> Result<()> {
    if deadline != u64::MAX
        && std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .ok()
            .is_none_or(|time| time.as_secs() >= deadline)
    {
        return Err(Error::new("STALE_PLAN", "Preview expired before dispatch"));
    }
    Ok(())
}
fn worker(config: &Config, deadline: u64, build: Option<&str>, input: &Value) -> Result<Value> {
    let worker = &config.worker;
    let fail = |message| Error::new("WORKER_ERROR", message);
    crate::worker_auth::verify(worker)?;
    let directory = tempfile::tempdir().map_err(|e| fail(e.to_string()))?;
    let mut command = Command::new(&worker.executable);
    command.env_clear();
    crate::worker_auth::configure(
        worker,
        &mut command,
        directory.path(),
        crate::worker_auth::Entry::Slides,
    );
    if let Some(expected) = build {
        config.kit_check_build(expected)?;
        // Unsealed pilot interpreters must not reuse adjacent bytecode.
        command.env("PYTHONPYCACHEPREFIX", directory.path().join("cache"));
    }
    check_expiry(deadline)?;
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| fail(format!("Unable to start configured LangGraph worker: {e}")))?;
    let mut stdout = child.stdout.take().expect("piped");
    let reader = std::thread::spawn(move || {
        let mut output = Vec::new();
        stdout
            .by_ref()
            .take(1_048_577)
            .read_to_end(&mut output)
            .map(|_| output)
    });
    let bytes = input.to_string();
    if bytes.len() > 4096 {
        let _ = child.kill();
        let _ = child.wait();
        return Err(Error::new(
            "INVALID_INPUT",
            "Native worker entry exceeds the local input limit",
        ));
    }
    if let Err(error) = child
        .stdin
        .take()
        .expect("piped")
        .write_all(bytes.as_bytes())
    {
        let _ = child.kill();
        let _ = child.wait();
        return Err(fail(format!("Unable to send worker input: {error}")));
    }
    let status = child
        .wait_timeout(Duration::from_millis(worker.timeout_ms))
        .map_err(|e| fail(e.to_string()))?;
    let Some(status) = status else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "LangGraph worker exceeded the configured time budget",
        ));
    };
    crate::worker_auth::admitted(worker)?;
    let output = reader
        .join()
        .map_err(|_| fail("Unable to read worker output".into()))?
        .map_err(|e| fail(e.to_string()))?;
    if !status.success() || output.len() > 1_048_576 {
        if let Ok(error) = serde_json::from_slice::<Value>(&output)
            && error["code"] == "FIXTURE_MISS"
        {
            return Err(Error::new(
                "FIXTURE_MISS",
                "Authorize all required fixture reads before replay",
            ));
        }
        return Err(fail(
            "LangGraph worker failed or exceeded the output limit".into(),
        ));
    }
    serde_json::from_slice(&output).map_err(|e| fail(format!("Invalid worker result: {e}")))
}
