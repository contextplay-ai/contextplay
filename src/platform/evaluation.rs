//! Versioned cases, paired factorial trials, and independent holdout evaluation.

use super::*;
mod pages;
mod quality;
pub(super) mod statistics;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

const METRICS: &[&str] = &["quality", "latency_ms", "tokens", "cost_usd"];

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Objective {
    metric: String,
    direction: Direction,
    threshold: Option<f64>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum Direction {
    Minimize,
    Maximize,
}

impl Objective {
    fn utility(&self, value: f64) -> f64 {
        match self.direction {
            Direction::Minimize => -value,
            Direction::Maximize => value,
        }
    }

    fn passes(&self, values: &Value) -> bool {
        values[&self.metric].as_f64().is_some_and(|value| {
            self.threshold
                .is_none_or(|threshold| self.utility(value) >= self.utility(threshold))
        })
    }
}

pub(super) fn create_dataset(store: &Store, input: Value) -> Result<Value> {
    known_fields(&input, "dataset request", &["name", "split", "cases"])?;
    let name = required_str(&input, "name")?;
    let split = required_str(&input, "split")?;
    if !matches!(split, "development" | "selection" | "holdout") {
        return Err(invalid(
            "Dataset split must be development, selection or holdout",
        ));
    }
    let cases = input["cases"]
        .as_array()
        .filter(|cases| !cases.is_empty() && cases.len() <= store.service.config.platform.max_cases)
        .ok_or_else(|| {
            invalid(format!(
                "Provide between 1 and {} cases",
                store.service.config.platform.max_cases
            ))
        })?;
    let mut case_ids = BTreeSet::new();
    let mut example_digests = BTreeSet::new();
    let mut normalized = Vec::new();
    for case in cases {
        known_fields(
            case,
            "dataset case",
            &[
                "id",
                "input",
                "run",
                "checks",
                "group",
                "slice",
                "observed_at",
                "direct_upstream",
            ],
        )?;
        let id = identifier(required_str(case, "id")?)?;
        if !case_ids.insert(id) {
            return Err(invalid("Case IDs must be unique within a dataset"));
        }
        let source_run = case["run"].as_str();
        let entry = if let Some(id) = source_run {
            if case.get("input").is_some() {
                return Err(invalid("Provide either case input or a completed run ID"));
            }
            let run = store.get("runs", id)?;
            let plan = store.get("plans", required_str(&run, "plan")?)?;
            if run["status"] != "completed" || plan["scope"] != "workflow" {
                return Err(invalid("Case sources require a completed workflow run"));
            }
            plan["input"].clone()
        } else {
            case.get("input")
                .filter(|input| input.is_object())
                .cloned()
                .ok_or_else(|| invalid("Case input must be an object"))?
        };
        if !example_digests.insert(digest(&entry)) {
            return Err(invalid("Case inputs must be unique within a dataset"));
        }
        let checks = match case.get("checks") {
            Some(Value::Array(checks)) => checks.clone(),
            None => Vec::new(),
            _ => return Err(invalid("checks must be an array")),
        };
        if checks.len() > 64 {
            return Err(invalid("A case can contain up to 64 assertions"));
        }
        for check in &checks {
            known_fields(
                check,
                "case assertion",
                &["path", "equals", "contains", "exists", "excludes"],
            )?;
            let path = check["path"]
                .as_str()
                .ok_or_else(|| invalid("Each assertion needs a JSON pointer path"))?;
            parse_pointer(path)?;
            let conditions = ["equals", "contains", "exists", "excludes"]
                .iter()
                .filter(|field| check.get(**field).is_some())
                .count();
            if conditions != 1
                || (check.get("exists").is_some() && !check["exists"].is_boolean())
                || ["contains", "excludes"].iter().any(|op| {
                    check.get(*op).is_some()
                        && !check[*op]
                            .as_str()
                            .is_some_and(|text| !text.trim().is_empty())
                })
            {
                return Err(invalid(
                    "Assertions need one equals, exists, contains or excludes condition",
                ));
            }
        }
        let categorical = |field: &str| match case.get(field) {
            None | Some(Value::Null) => Ok(None),
            _ => required_str(case, field).and_then(identifier).map(Some),
        };
        let group = categorical("group")?;
        let slice = categorical("slice")?;
        let observed_at =
            match case.get("observed_at") {
                None | Some(Value::Null) => None,
                Some(value) => Some(value.as_u64().filter(|stamp| *stamp <= now()).ok_or_else(
                    || invalid("observed_at must be a past Unix timestamp in seconds"),
                )?),
            };
        let direct_upstream = match case.get("direct_upstream") {
            None => Value::Null,
            Some(value) if value.is_object() && source_run.is_none() => value.clone(),
            _ => {
                return Err(invalid(
                    "Use direct_upstream only as an object without a saved run boundary",
                ));
            }
        };
        normalized.push(
            json!({"id":id,"input":entry,"checks":checks,"group":group,"run":source_run,
            "slice":slice,"observed_at":observed_at,"direct_upstream":direct_upstream}),
        );
    }
    let contents = json!({"name":name,"split":split,"cases":normalized});
    let id = digest(&contents);
    let existing = store.items("datasets")?;
    if let Some(existing) = existing.iter().find(|item| item["id"] == id) {
        return Ok(public_resource("datasets", existing.clone()));
    }
    for prior in existing.iter().filter(|item| item["split"] != split) {
        disjoint(
            &normalized,
            prior["cases"].as_array().expect("stored cases"),
        )?;
    }
    let version = existing
        .into_iter()
        .filter(|item| item["name"] == name && item["split"] == split)
        .filter_map(|item| item["version"].as_u64())
        .max()
        .unwrap_or(0)
        + 1;
    let dataset = json!({"id":id,"name":name,"version":version,"split":split,"cases":normalized,
        "case_count":cases.len(),"actor":store.actor,"created_at":now()});
    store.put("datasets", &dataset)?;
    Ok(public_resource("datasets", dataset))
}

fn parse_pointer(pointer: &str) -> Result<Vec<String>> {
    if pointer.is_empty() {
        return Ok(Vec::new());
    }
    let suffix = pointer
        .strip_prefix('/')
        .ok_or_else(|| invalid("Paths must be valid RFC 6901 JSON pointers"))?;
    suffix
        .split('/')
        .map(|segment| {
            let mut chars = segment.chars();
            let mut value = String::new();
            while let Some(character) = chars.next() {
                if character != '~' {
                    value.push(character);
                    continue;
                }
                match chars.next() {
                    Some('0') => value.push('~'),
                    Some('1') => value.push('/'),
                    _ => return Err(invalid("Invalid escape in a JSON pointer")),
                }
            }
            Ok(value)
        })
        .collect()
}

fn set_dimension(context: &mut Value, path: &[String], value: Value) -> Result<()> {
    // A dimension is independently inherited by its consuming call.
    if path.len() != 3 || path.iter().any(|component| component.is_empty()) {
        return Err(invalid(
            "A matrix dimension path must select /agent/call/dimension",
        ));
    }
    let mut cursor = context;
    for key in &path[..2] {
        cursor = cursor
            .as_object_mut()
            .ok_or_else(|| invalid("Dimension path crosses a non-object"))?
            .entry(key.clone())
            .or_insert_with(|| json!({}));
    }
    cursor
        .as_object_mut()
        .ok_or_else(|| invalid("Call overrides must be objects"))?
        .insert(path[2].clone(), value);
    Ok(())
}

type Binding = (String, String);

fn matrix_bindings(
    store: &Store,
    scope: &str,
    target: Option<&str>,
    call: Option<&str>,
    dimensions: &Value,
) -> Result<BTreeSet<Binding>> {
    let agents = runtime::scope_agents(store, scope, target)?;
    let mut bindings = BTreeSet::new();
    for dimension in dimensions.as_array().expect("policy checked dimensions") {
        let pointer = required_str(dimension, "path")?;
        let path = parse_pointer(pointer)?;
        let [agent, call_id, field] = path.as_slice() else {
            return Err(invalid(
                "A matrix dimension path must select /agent/call/dimension",
            ));
        };
        let calls = agents
            .iter()
            .find(|candidate| candidate["id"] == agent.as_str())
            .and_then(|candidate| candidate["calls"].as_array())
            .ok_or_else(|| {
                invalid(format!(
                    "Matrix dimension {pointer} is outside the selected execution scope"
                ))
            })?;
        let selected_call = call.or_else(|| calls.first().and_then(|item| item["id"].as_str()));
        if scope == "prompt" && selected_call != Some(call_id.as_str()) {
            return Err(invalid(format!(
                "Matrix dimension {pointer} is outside the selected model call"
            )));
        }
        if !calls
            .iter()
            .any(|item| item["id"] == call_id.as_str() && item["context"].get(field).is_some())
        {
            return Err(invalid(format!(
                "Matrix dimension {pointer} is not a registered context field"
            )));
        }
        bindings.insert((agent.clone(), call_id.clone()));
    }
    Ok(bindings)
}

fn objectives(input: &Value) -> Result<Vec<Objective>> {
    let objectives: Vec<Objective> = match input.get("objectives") {
        Some(value) => serde_json::from_value(value.clone()).map_err(|e| invalid(e.to_string()))?,
        None => vec![Objective {
            metric: "quality".into(),
            direction: Direction::Maximize,
            threshold: None,
        }],
    };
    let mut metrics = BTreeSet::new();
    if objectives.is_empty()
        || objectives.iter().any(|o| {
            !METRICS.contains(&o.metric.as_str())
                || !metrics.insert(&o.metric)
                || o.threshold
                    .is_some_and(|limit| limit < 0.0 || (o.metric == "quality" && limit > 1.0))
        })
    {
        return Err(invalid(
            "Objectives require unique supported metrics and valid bounds",
        ));
    }
    Ok(objectives)
}

fn disjoint(left: &[Value], right: &[Value]) -> Result<()> {
    let inputs = left
        .iter()
        .map(|case| digest(&case["input"]))
        .collect::<BTreeSet<_>>();
    let ids = left
        .iter()
        .filter_map(|case| case["id"].as_str())
        .collect::<BTreeSet<_>>();
    let groups = left
        .iter()
        .filter_map(|case| case["group"].as_str())
        .collect::<BTreeSet<_>>();
    if right.iter().any(|case| {
        inputs.contains(&digest(&case["input"]))
            || case["id"].as_str().is_some_and(|id| ids.contains(id))
            || case["group"]
                .as_str()
                .is_some_and(|group| groups.contains(group))
    }) {
        return Err(invalid(
            "Dataset splits share case IDs, inputs, or grouping keys",
        ));
    }
    Ok(())
}

struct Study {
    bindings: BTreeSet<Binding>,
    selection: Value,
    baseline: Value,
    objectives: Vec<Objective>,
    repeats: usize,
}

impl Study {
    // A new split starts a fresh worker. Do not spend again on the survivors
    // of an incomplete metered comparison, even if they passed individually.
    fn rank(&self, scores: &[Value], reasons: &mut Vec<&'static str>) -> Vec<usize> {
        if self.selection["_dispatch"].is_object()
            && scores
                .iter()
                .any(|score| score["call_count_complete"] != true)
        {
            reasons.push("INCOMPLETE_DISPATCH");
            return Vec::new();
        }
        pareto(scores, &self.objectives)
    }

    #[cfg(test)]
    fn score_pair(
        &self,
        results: &mut impl Iterator<Item = Result<Value>>,
        cases: &[Value],
        keep: bool,
        pairing: &statistics::Pairing,
        policy: &crate::core::EvaluationPolicy,
    ) -> Result<Value> {
        self.grade(
            || Ok([results.next().unwrap(), results.next().unwrap()]),
            cases,
            keep,
            pairing,
            policy,
        )
    }

    // A failed arm counts against a candidate. A failed page invalidates the whole study.
    fn grade(
        &self,
        mut next_pair: impl FnMut() -> Result<[Result<Value>; 2]>,
        cases: &[Value],
        keep: bool,
        pairing: &statistics::Pairing,
        policy: &crate::core::EvaluationPolicy,
    ) -> Result<Value> {
        let mut candidate = Accumulator::default();
        let mut baseline = Accumulator::default();
        let mut delta = Accumulator::default();
        let mut details = Vec::new();
        let mut total_calls = 0usize;
        let mut failures = 0usize;
        let mut forbidden_failures = 0usize;
        let mut slices: BTreeMap<String, Vec<f64>> = BTreeMap::new();
        let mut case_deltas = Accumulator::default();
        let mut paired_quality = statistics::PairedQuality::default();
        let mut groups: BTreeMap<String, Accumulator> = BTreeMap::new();
        let mut unvisited = BTreeSet::new();
        for case in cases {
            let mut repeated_delta = Accumulator::default();
            let mut case_qualities = Vec::new();
            let mut quality_deltas = Vec::new();
            for repeat in 0..self.repeats {
                let [left, right] = next_pair()?;
                let candidate_first = pairing.candidate_first(case, repeat);
                let (reference, changed) = if candidate_first {
                    (right, left)
                } else {
                    (left, right)
                };
                let reference = reference.map(runtime::normalize);
                let changed = changed.map(runtime::normalize);
                total_calls += reference.as_ref().map(runtime::used_calls).unwrap_or(0);
                total_calls += changed.as_ref().map(runtime::used_calls).unwrap_or(0);
                let mut detail = json!({"case":case["id"],"repeat":repeat+1,
                    "first_arm":if candidate_first {"candidate"} else {"baseline"}});
                match (reference, changed) {
                    (Ok(reference), Ok(changed))
                        if reference["status"] == "success" && changed["status"] == "success" =>
                    {
                        let mut missing = self.bindings.clone();
                        for call in changed["calls"].as_array().into_iter().flatten() {
                            if call["status"] == "complete"
                                && (self.selection["scope"] != "prompt"
                                    || call["visit"] == self.selection["visit"])
                                && let (Some(agent), Some(call_id)) =
                                    (call["agent"].as_str(), call["call"].as_str())
                            {
                                missing.remove(&(agent.to_owned(), call_id.to_owned()));
                            }
                        }
                        let reached = missing.is_empty();
                        if !reached {
                            detail["unvisited_bindings"] = binding_report(&missing);
                            unvisited.extend(missing);
                        }
                        let reference = scores(case, &reference);
                        let forbidden =
                            case["checks"]
                                .as_array()
                                .expect("checks")
                                .iter()
                                .any(|check| {
                                    check.get("excludes").is_some()
                                        && !check_matches(check, &changed["output"])
                                });
                        forbidden_failures += usize::from(forbidden);
                        let changed = scores(case, &changed);
                        if let Some(score) = changed["quality"].as_f64() {
                            case_qualities.push(score);
                        }
                        detail["forbidden_failed"] = json!(forbidden);
                        let paired = difference(&reference, &changed);
                        if reached && let Some(value) = paired["quality"].as_f64() {
                            quality_deltas.push(value);
                        }
                        baseline.push(&reference);
                        candidate.push(&changed);
                        delta.push(&paired);
                        repeated_delta.push(&paired);
                        detail["candidate"] = changed;
                        detail["baseline"] = reference;
                        detail["delta"] = paired;
                    }
                    (reference, changed) => {
                        failures += 1;
                        detail["error"] = json!({"baseline":trial_error(reference),"candidate":trial_error(changed)});
                    }
                }
                if keep {
                    details.push(detail);
                }
            }
            if let Some(slice) = case["slice"].as_str()
                && case_qualities.len() == self.repeats
            {
                slices
                    .entry(slice.into())
                    .or_default()
                    .push(mean(&case_qualities));
            }
            paired_quality.record(case, &quality_deltas, self.repeats);
            let paired_mean = repeated_delta.means();
            case_deltas.push(&paired_mean);
            if keep && let Some(group) = case["group"].as_str() {
                groups.entry(group.into()).or_default().push(&paired_mean);
            }
        }
        let group_deltas = groups
            .iter()
            .map(|(group, stats)| {
                (
                    group,
                    json!({"delta":stats.means(),"case_counts":stats.counts()}),
                )
            })
            .collect::<BTreeMap<_, _>>();
        let metrics = candidate.means();
        let pairs = cases.len() * self.repeats;
        let eligible = failures == 0
            && forbidden_failures == 0
            && unvisited.is_empty()
            && self.objectives.iter().all(|objective| {
                (objective.metric != "quality" || paired_quality.all_scored())
                    && objective.passes(&metrics)
            });
        let slice_metrics = slices
            .iter()
            .map(|(slice, qualities)| {
                (
                    slice,
                    json!({"quality":mean(qualities),"cases":qualities.len()}),
                )
            })
            .collect::<BTreeMap<_, _>>();
        Ok(
            json!({"metrics":metrics,"baseline_metrics":baseline.means(),"delta":delta.means(),"eligible":eligible,
            "trials":details,"attempted_pairs":pairs,"completed_pairs":pairs-failures,"failures":failures,
            "unvisited_bindings":binding_report(&unvisited),
            "uncertainty":case_deltas.operational_intervals(),"paired_quality":paired_quality.report(pairing, policy),
            "group_deltas":group_deltas,"calls":total_calls,
            "forbidden_failures":forbidden_failures,"slice_metrics":slice_metrics,"call_count_complete":failures==0}),
        )
    }
}

fn binding_report(bindings: &BTreeSet<Binding>) -> Value {
    Value::Array(
        bindings
            .iter()
            .map(|(agent, call)| json!({"agent":agent,"call":call}))
            .collect(),
    )
}

fn trial_error(result: Result<Value>) -> Value {
    match result {
        Ok(value) => value["status"].clone(),
        Err(error) => json!(error.code),
    }
}

fn scores(case: &Value, result: &Value) -> Value {
    let checks = case["checks"].as_array().expect("validated case");
    let quality = (!checks.is_empty()).then(|| {
        checks
            .iter()
            .filter(|check| check_matches(check, &result["output"]))
            .count() as f64
            / checks.len() as f64
    });
    json!({"quality":quality,"latency_ms":result["metrics"]["latency_ms"],
        "tokens":result["metrics"]["tokens"],"cost_usd":result["metrics"]["cost_usd"]})
}

fn check_matches(check: &Value, output: &Value) -> bool {
    let found = output.pointer(check["path"].as_str().expect("validated pointer"));
    if let Some(expected) = check.get("equals") {
        return found == Some(expected);
    }
    if let Some(expected) = check["exists"].as_bool() {
        return found.is_some() == expected;
    }
    if let Some(excluded) = check["excludes"].as_str() {
        return found
            .and_then(Value::as_str)
            .is_some_and(|text| !text.contains(excluded));
    }
    found.and_then(Value::as_str).is_some_and(|value| {
        value.contains(check["contains"].as_str().expect("validated contains"))
    })
}

fn difference(baseline: &Value, candidate: &Value) -> Value {
    METRICS
        .iter()
        .filter_map(|metric| {
            Some((
                (*metric).to_owned(),
                json!(candidate[*metric].as_f64()? - baseline[*metric].as_f64()?),
            ))
        })
        .collect::<serde_json::Map<_, _>>()
        .into()
}

#[derive(Default)]
struct Accumulator(BTreeMap<String, Vec<f64>>);
impl Accumulator {
    fn push(&mut self, values: &Value) {
        for metric in METRICS {
            if let Some(value) = values[*metric].as_f64() {
                self.0.entry((*metric).into()).or_default().push(value);
            }
        }
    }

    fn means(&self) -> Value {
        json!(
            self.0
                .iter()
                .map(|(key, values)| (key, mean(values)))
                .collect::<BTreeMap<_, _>>()
        )
    }

    fn counts(&self) -> Value {
        json!(
            self.0
                .iter()
                .map(|(key, values)| (key, values.len()))
                .collect::<BTreeMap<_, _>>()
        )
    }

    fn operational_intervals(&self) -> Value {
        json!(self.0.iter().filter(|(metric,values)| metric.as_str() != "quality" && values.len()>1).map(|(metric, values)| {
            let avg = mean(values);
            let variance = values.iter().map(|value| (value-avg).powi(2)).sum::<f64>()/(values.len()-1) as f64;
            let half = 1.96*(variance/values.len() as f64).sqrt();
            (metric,json!({"n":values.len(),"lower":avg-half,"upper":avg+half,"method":"normal_approximation"}))
        }).collect::<BTreeMap<_,_>>())
    }
}

fn mean(values: &[f64]) -> f64 {
    values.iter().sum::<f64>() / values.len() as f64
}

fn pareto(variants: &[Value], objectives: &[Objective]) -> Vec<usize> {
    let eligible = variants
        .iter()
        .enumerate()
        .filter(|(_, variant)| variant["eligible"] == true)
        .collect::<Vec<_>>();
    let dominates = |a: &Value, b: &Value| {
        let mut improved = false;
        for objective in objectives {
            let av = objective.utility(
                a["metrics"][&objective.metric]
                    .as_f64()
                    .expect("eligible metric"),
            );
            let bv = objective.utility(
                b["metrics"][&objective.metric]
                    .as_f64()
                    .expect("eligible metric"),
            );
            if av < bv {
                return false;
            }
            improved |= av > bv;
        }
        improved
    };
    let mut frontier = eligible
        .iter()
        .filter(|(_, value)| !eligible.iter().any(|(_, other)| dominates(other, value)))
        .map(|(index, _)| *index)
        .collect::<Vec<_>>();
    frontier.sort_by(|left, right| {
        for objective in objectives {
            let value = |index: usize| {
                objective.utility(
                    variants[index]["metrics"][&objective.metric]
                        .as_f64()
                        .expect("eligible metric"),
                )
            };
            let order = value(*right).total_cmp(&value(*left));
            if !order.is_eq() {
                return order;
            }
        }
        left.cmp(right)
    });
    frontier
}

fn hydrate_cases(store: &Store, cases: &[Value], selection: &Value) -> Result<Vec<Value>> {
    cases
        .iter()
        .map(|case| {
            let mut hydrated = case.clone();
            if selection["scope"] != "workflow"
                && let Some(id) = case["run"].as_str()
                && let Some(boundary) =
                    runtime::lookup_boundary(store, &json!({"boundary_run":id}))?
            {
                hydrated["boundary"] = boundary;
            }
            Ok(hydrated)
        })
        .collect()
}

fn release_contract_matches(store: &Store, context: &Value) -> bool {
    let registered = effective_context(store, &json!({}));
    let edited = effective_context(store, context);
    registered.as_object().is_some_and(|agents| {
        agents.iter().all(|(agent, calls)| {
            calls.as_object().is_some_and(|calls| {
                calls.iter().all(|(call, original)| {
                    let effective = &edited[agent][call];
                    effective["upstream"]
                        .as_object()
                        .is_some_and(|upstream| upstream.is_empty())
                        && effective["tools"] == original["tools"]
                        && effective["output_schema"] == original["output_schema"]
                })
            })
        })
    })
}

/// Recheck queued study scope, baseline, and proposed slots against the current archive.
pub(super) fn check_study_adoption(
    store: &Store,
    input: &Value,
    resolution: Option<&Value>,
) -> Result<()> {
    let archives = adoption::Fence::load(store)?;
    if archives.is_empty() {
        return Ok(());
    }
    let (scope, target, call) = runtime::scope_details(store, input, resolution)?;
    archives.selection(store, &scope, target.as_deref(), call.as_deref())?;
    let baseline = store.get("versions", required_str(input, "baseline")?)?;
    archives.detached(store, &baseline["context"])?;
    let dimensions = input["dimensions"]
        .as_array()
        .ok_or_else(|| invalid("Expected matrix dimensions"))?;
    for item in dimensions {
        let path = parse_pointer(required_str(item, "path")?)?;
        let [agent, call, _] = path.as_slice() else {
            return Err(invalid(
                "A matrix dimension path must select /agent/call/dimension",
            ));
        };
        archives.call(agent, call)?;
    }
    Ok(())
}

/// Check a study as a client submits it, either directly or to the team queue.
pub(super) fn check_study_fields(input: &Value) -> Result<()> {
    known_fields(
        input,
        "study request",
        &[
            "baseline",
            "dataset",
            "selection",
            "holdout",
            "scope",
            "target",
            "call",
            "binding",
            "visit",
            "repeats",
            "max_calls",
            "dimensions",
            "objectives",
            "exception",
        ],
    )
}

pub(super) fn experiment(store: &Store, input: Value, key: &str) -> Result<Value> {
    // A journal marks a claimed job. Its sealed body was admitted earlier, maybe by an older release.
    if store.service.study_journal.is_none() {
        check_study_fields(&input)?;
    }
    let resolved = runtime::binding::select(store, &input)?;
    let (scope, target, call) = runtime::scope_details(store, &input, resolved.as_ref())?;
    let visit = runtime::selected_visit(store, &input, &scope, target.as_deref(), call.as_deref())?;
    let mut selection = json!({"scope":scope,"target":target,"call":call,"visit":visit});
    let baseline = store.get("versions", required_str(&input, "baseline")?)?;
    let archives = adoption::Fence::load(store)?;
    archives.selection(store, &scope, target.as_deref(), call.as_deref())?;
    archives.detached(store, &baseline["context"])?;
    let dataset = store.get("datasets", required_str(&input, "dataset")?)?;
    if !matches!(dataset["split"].as_str(), Some("development" | "selection")) {
        return Err(invalid(
            "Use a development or selection dataset for candidate ranking",
        ));
    }
    let selection_set = input["selection"]
        .as_str()
        .map(|id| store.get("datasets", id))
        .transpose()?;
    if selection_set
        .as_ref()
        .is_some_and(|item| item["split"] != "selection" || dataset["split"] != "development")
    {
        return Err(invalid(
            "A separate selection split requires a development ranking dataset",
        ));
    }
    let holdout = input["holdout"]
        .as_str()
        .map(|id| store.get("datasets", id))
        .transpose()?;
    if holdout
        .as_ref()
        .is_some_and(|dataset| dataset["split"] != "holdout")
    {
        return Err(invalid(
            "Final evaluation needs a separately versioned holdout dataset",
        ));
    }
    let cases = dataset["cases"].as_array().expect("stored cases");
    let holdout_cases = holdout
        .as_ref()
        .map(|dataset| dataset["cases"].as_array().expect("stored cases"));
    let selection_cases = selection_set
        .as_ref()
        .map(|dataset| dataset["cases"].as_array().expect("stored cases"));
    if let Some(selection_cases) = selection_cases {
        disjoint(cases, selection_cases)?;
    }
    if let Some(holdout_cases) = holdout_cases {
        disjoint(cases, holdout_cases)?;
        if let Some(selection_cases) = selection_cases {
            disjoint(selection_cases, holdout_cases)?;
        }
    }
    let repeats = match input.get("repeats") {
        None => 1,
        Some(value) => value
            .as_u64()
            .and_then(|value| usize::try_from(value).ok())
            .filter(|n| (1..=10).contains(n))
            .ok_or_else(|| invalid("repeats must be an integer from 1 to 10"))?,
    };
    let grant = release::governance::exceptions::admit(store, &input)?;
    quality::check_edits(store, &input["dimensions"], grant.is_some())?;
    let bindings = matrix_bindings(
        store,
        &scope,
        target.as_deref(),
        call.as_deref(),
        &input["dimensions"],
    )?;
    for (agent, call) in &bindings {
        archives.call(agent, call)?;
    }
    let max_trials = store.service.config.platform.max_trials;
    let grid = pages::Grid::new(&input["dimensions"], max_trials)?;
    let trial_count = (cases
        .len()
        .saturating_add(selection_cases.map_or(0, Vec::len))
        .saturating_mul(grid.len())
        .saturating_add(holdout_cases.map_or(0, Vec::len)))
    .saturating_mul(2)
    .saturating_mul(repeats);
    if trial_count > max_trials {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            format!("Operation needs {trial_count} arms; maximum is {max_trials}"),
        ));
    }
    let decision = runtime::matrix_decision(store, &selection)?;
    let estimate = (decision.arm_inferences as usize).saturating_mul(trial_count);
    let cap = runtime::budget(store, &input)?;
    runtime::bound(estimate, cap)?;
    let objectives = objectives(&input)?;
    // Keep the private accounting identity tied to the resolved binding, not
    // merely the caller's alias text. Preserve legacy unnamed digests.
    let mut dispatch_input = input.clone();
    if let Some(resolved) = resolved.as_ref() {
        selection["binding_resolution"] = resolved.clone();
        dispatch_input["binding_resolution"] = runtime::binding::identity(resolved);
    }
    selection["_dispatch"] = runtime::accounting::study(store, key, &dispatch_input)?;
    let study = Study {
        bindings,
        selection,
        baseline,
        objectives,
        repeats,
    };
    let mut review_reasons = holdout_cases.map_or_else(
        || vec!["INDEPENDENT_HOLDOUT_REQUIRED"],
        |holdout| {
            quality::input_readiness(store, cases, selection_cases.map(Vec::as_slice), holdout)
        },
    );
    // If a worker dies before the project commits its receipt, rebuilding the
    // same guarded study must not shuffle the undispatched arm ahead of it.
    let id = if study.selection["_dispatch"].is_object() {
        digest(&study.selection["_dispatch"])
    } else if store.service.study_journal.is_some() {
        digest(&json!([
            "contextplay.queued-study.v1",
            store.actor,
            store.project,
            store.id,
            key
        ]))
    } else {
        new_id()
    };
    let policy = &store.service.config.platform.evaluation;
    let pairing_report = json!({"method":statistics::ORDER_METHOD,"seed":id});
    let mut pages = pages::Cursor::new(store, &study, &decision, &grid, &id, &input)?;
    let cases = hydrate_cases(store, cases, &study.selection)?;
    let indexes = (0..grid.len()).collect::<Vec<_>>();
    let mut variants = pages.score_split(&dataset, &cases, &indexes, true)?;
    for result in &variants {
        if result["eligible"] == true {
            save_version(store, &result["context"], study.baseline["id"].as_str())?;
        }
    }
    let dev_frontier = study.rank(&variants, &mut review_reasons);
    let frontier = if let Some(selection_cases) = selection_cases {
        if dev_frontier.is_empty() {
            Vec::new()
        } else {
            let selection_cases = hydrate_cases(store, selection_cases, &study.selection)?;
            let ranked = pages.score_split(
                selection_set.as_ref().expect("selected dataset"),
                &selection_cases,
                &dev_frontier,
                false,
            )?;
            let selected = study
                .rank(&ranked, &mut review_reasons)
                .iter()
                .map(|index| dev_frontier[*index])
                .collect();
            for (index, score) in dev_frontier.into_iter().zip(ranked) {
                variants[index]["selection"] = score;
            }
            selected
        }
    } else {
        dev_frontier
    };
    let winner = frontier.first().map(|index| variants[*index]["id"].clone());
    let mut final_result = Value::Null;
    let mut evidence = Value::Null;
    let mut contract_valid = Value::Null;
    let mut rejected = false;
    if let Some(&winner) = frontier.first() {
        let chosen = save_version(
            store,
            &variants[winner]["context"],
            study.baseline["id"].as_str(),
        )?;
        let release_eligible = release_contract_matches(store, &study.baseline["context"])
            && release_contract_matches(store, &variants[winner]["context"]);
        contract_valid = json!(release_eligible);
        if !release_eligible {
            review_reasons.push("RELEASE_CONTRACT_MODIFIED");
            rejected = true;
        }
        if scope != "workflow" {
            review_reasons.push("FULL_WORKFLOW_REQUIRED");
        }
        let independent = !review_reasons.iter().any(|reason| {
            matches!(
                *reason,
                "INSUFFICIENT_INDEPENDENT_GROUPS"
                    | "INSUFFICIENT_SLICE_COVERAGE"
                    | "TEMPORAL_SPLIT_UNVERIFIED"
                    | "INSUFFICIENT_LABELS"
            )
        });
        let holdout_available = if let Some(cases) = holdout_cases.filter(|_| independent) {
            let available = quality::reserve_holdout(store, cases)?;
            if !available {
                review_reasons.push("HOLDOUT_USAGE_LIMIT");
            }
            available
        } else {
            false
        };
        if let Some(holdout_cases) = holdout_cases.filter(|_| holdout_available) {
            let holdout_cases = hydrate_cases(store, holdout_cases, &study.selection)?;
            final_result = pages
                .score_split(
                    holdout.as_ref().expect("selected holdout"),
                    &holdout_cases,
                    &[winner],
                    false,
                )?
                .pop()
                .expect("one holdout candidate");
            if !statistics::satisfies_floor(&final_result["paired_quality"], policy) {
                let reason = if final_result["paired_quality"]["unavailable_reason"].is_string() {
                    "PAIRED_QUALITY_UNAVAILABLE"
                } else {
                    "PAIRED_QUALITY_FLOOR_FAILED"
                };
                review_reasons.push(reason);
                rejected = true;
            }
            let slice_metrics = final_result
                .as_object_mut()
                .expect("aggregate")
                .remove("slice_metrics")
                .unwrap_or_default();
            let unvisited = reports_unvisited(&final_result);
            if unvisited {
                review_reasons.push("UNVISITED_HOLDOUT_BINDINGS");
                rejected = true;
            }
            if final_result["forbidden_failures"].as_u64().unwrap_or(0) > 0 {
                review_reasons.push("FORBIDDEN_OUTPUT");
                rejected = true;
            }
            if final_result["failures"].as_u64().unwrap_or(0) > 0 {
                review_reasons.push("INCOMPLETE_HOLDOUT");
            } else if (!unvisited && final_result["eligible"] != true)
                || final_result["metrics"]["quality"]
                    .as_f64()
                    .is_some_and(|score| {
                        score < store.service.config.platform.evaluation.min_holdout_quality
                    })
            {
                review_reasons.push("HOLDOUT_QUALITY_OR_OBJECTIVE_FAILED");
                rejected = true;
            }
            if final_result["metrics"]["quality"].is_null()
                && !review_reasons.contains(&"INSUFFICIENT_LABELS")
            {
                review_reasons.push("INSUFFICIENT_LABELS");
            }
            if !review_reasons.contains(&"INSUFFICIENT_SLICE_COVERAGE")
                && !quality::slices_pass(store, &slice_metrics)
            {
                review_reasons.push("SLICE_QUALITY_FAILED");
                rejected = true;
            }
            if pages.provider_enabled() {
                review_reasons.push("OFFLINE_REPLAY_REQUIRED");
            }
            if review_reasons.is_empty() {
                let at = now();
                let (policy, worker) = release::evidence_build(store)?;
                let expiry = at.saturating_add(store.service.config.platform.review_seconds);
                let expiry = store
                    .service
                    .config
                    .worker_pin()
                    .map_or(expiry, |(_, until)| expiry.min(until));
                let mut claim = json!({"experiment":id,"workflow_digest":store.workflow["discovery"]["workflow_digest"],
                    "baseline":study.baseline["id"],"candidate":chosen["id"],"dataset":dataset["id"],
                    "selection":selection_set.as_ref().map(|dataset| &dataset["id"]),
                    "holdout":holdout.as_ref().map(|dataset| &dataset["id"]),"results":final_result,
                    "pairing":pairing_report,"paired_quality":final_result["paired_quality"],
                    "scope":scope,"grader":"assertions-v1","execution":"offline","policy":"platform-release-v1",
                    "quality_gate":{"status":"eligible","labeled_cases":holdout_cases.len(),
                        "independent_groups":quality::independent_groups(&holdout_cases),
                        "temporal_order_checked":store.service.config.platform.evaluation.require_temporal_order,
                        "required_slices_checked":store.service.config.platform.evaluation.required_slices.len()},
                    "policy_digest":policy,"worker_digest":worker,
                    "objectives":study.objectives,"created_at":at,"expires_at":expiry});
                if let Some(resolved) = resolved.as_ref() {
                    let sunset = runtime::binding::deadline(Some(resolved))?;
                    claim["binding_resolution"] = resolved.clone();
                    claim["expires_at"] = json!(expiry.min(sunset));
                }
                if let Some(approval) = &grant {
                    claim["expires_at"] = json!(
                        claim["expires_at"]
                            .as_u64()
                            .unwrap_or_default()
                            .min(approval["expires_at"].as_u64().unwrap_or_default())
                    );
                    claim["exception"] = approval.clone();
                }
                evidence = json!({"digest":digest(&claim),"claim":claim});
            }
        }
    }
    pages.finish()?;
    if winner.is_none() {
        if variants
            .iter()
            .any(|variant| reports_unvisited(variant) || reports_unvisited(&variant["selection"]))
        {
            review_reasons.push("UNVISITED_EDIT_BINDINGS");
        }
        review_reasons.push("NO_ELIGIBLE_CANDIDATE");
        rejected = true;
    }
    let release_status = if evidence.is_object() {
        "eligible"
    } else if rejected {
        "rejected"
    } else {
        "review_required"
    };
    let calls = variants
        .iter()
        .map(|variant| {
            variant["calls"].as_u64().unwrap_or(0)
                + variant["selection"]["calls"].as_u64().unwrap_or(0)
        })
        .sum::<u64>()
        + final_result["calls"].as_u64().unwrap_or(0);
    runtime::bound(usize::try_from(calls).unwrap_or(usize::MAX), cap)?;
    let mut result = json!({"id":id,"status":"completed","dataset":dataset["id"],"baseline":study.baseline["id"],
        "pairing":pairing_report,
        "selection_dataset":selection_set.as_ref().map(|dataset| &dataset["id"]),
        "dimensions":input["dimensions"],"objectives":study.objectives,"variants":variants,"winner":winner,
        "winner_version":frontier.first().map(|index| &variants[*index]["version"]),
        "pareto":frontier.iter().map(|index| &variants[*index]["id"]).collect::<Vec<_>>(),
        "holdout":final_result,"holdout_dataset":holdout.as_ref().map(|dataset| &dataset["id"]),
        "evidence":evidence,"release_contract_valid":contract_valid,
        "release_decision":{"status":release_status,"reasons":review_reasons},"estimated_calls":estimate,"actual_calls":calls,"max_calls":cap,"repeats":repeats,
        "scope":scope,"target":target,"call":call,"visit":visit,"call_count_complete":variants.iter().all(|v| v["call_count_complete"]==true && v["selection"]["call_count_complete"] != false) && final_result["call_count_complete"]!=false,
        "actor":store.actor,"created_at":now()});
    if let Some(resolved) = resolved {
        result["binding_resolution"] = resolved;
    }
    if let Some(trust) = crate::worker_auth::admitted(&store.service.config.worker)? {
        result["worker_admission"] = json!(trust);
    }
    if let Some(approval) = grant {
        result["exception"] = approval;
        if store.service.governance_deadline() <= now() {
            return Err(Error::new(
                "POLICY_DENIED",
                "The approved study exception expired",
            ));
        }
    }
    store.put("experiments", &result)?;
    Ok(result)
}

fn reports_unvisited(result: &Value) -> bool {
    result["unvisited_bindings"]
        .as_array()
        .is_some_and(|items| !items.is_empty())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ungraded_cases_do_not_use_worker_quality() {
        let result = json!({"output":"draft","metrics":{"quality":1.0,"tokens":10}});
        assert!(scores(&json!({"checks":[]}), &result)["quality"].is_null());
        assert_eq!(
            scores(
                &json!({"checks":[{"path":"","equals":"published"}]}),
                &result
            )["quality"]
                .as_f64(),
            Some(0.0),
        );
    }

    #[test]
    fn quality_objectives_do_not_rank_an_incompletely_labeled_dataset() {
        let case = |id, checks| json!({"id":id,"group":id,"checks":checks});
        let cases = [
            case("labeled", json!([{"path":"","equals":"output"}])),
            case("unlabeled", json!([])),
        ];
        let study = Study {
            bindings: BTreeSet::new(),
            selection: json!({"scope":"workflow"}),
            baseline: json!({}),
            objectives: objectives(&json!({})).unwrap(),
            repeats: 1,
        };
        let arm = json!({"status":"success","output":"output","calls":[]});
        let report = study
            .score_pair(
                &mut [arm.clone(), arm.clone(), arm.clone(), arm]
                    .into_iter()
                    .map(Ok),
                &cases,
                true,
                &statistics::Pairing::new("unit", &json!("dataset"), 0),
                &crate::core::EvaluationPolicy::default(),
            )
            .unwrap();
        assert_eq!(report["metrics"]["quality"].as_f64(), Some(1.0));
        assert_eq!(report["paired_quality"]["unlabeled_cases"], 1);
        assert_eq!(report["eligible"], false);
    }

    #[test]
    fn successful_arms_cannot_rank_an_unvisited_edit() {
        let study = Study {
            bindings: BTreeSet::from([("analysis".into(), "analyze".into())]),
            selection: json!({"scope":"workflow"}),
            baseline: json!({}),
            objectives: objectives(&json!({})).unwrap(),
            repeats: 1,
        };
        let cases = [json!({"id":"battery","checks":[{"path":"","exists":true}]})];
        let arm = |agent, call, status| {
            json!({"status":"success","output":{"answer":"evidence"},
                "calls":[{"agent":agent,"call":call,"status":status}],"counts":{"model":1}})
        };
        let pairing = statistics::Pairing::new("unit", &json!("dataset"), 0);
        let policy = crate::core::EvaluationPolicy::default();
        let score = |candidate| {
            let baseline = arm("analysis", "analyze", "complete");
            let pair = if pairing.candidate_first(&cases[0], 0) {
                [candidate, baseline]
            } else {
                [baseline, candidate]
            };
            study
                .score_pair(
                    &mut pair.into_iter().map(Ok),
                    &cases,
                    true,
                    &pairing,
                    &policy,
                )
                .unwrap()
        };
        let skipped = score(arm("research", "gather", "complete"));
        let incomplete = score(arm("analysis", "analyze", "incomplete"));
        let visited = score(arm("analysis", "analyze", "complete"));
        assert_eq!(skipped["metrics"]["quality"], 1.0);
        assert_eq!(skipped["completed_pairs"], 1);
        assert_eq!(
            skipped["unvisited_bindings"],
            json!([{"agent":"analysis","call":"analyze"}])
        );
        assert!(pareto(&[skipped.clone(), incomplete.clone()], &study.objectives).is_empty());
        assert_eq!(
            pareto(&[skipped, incomplete, visited], &study.objectives),
            vec![2]
        );
    }

    #[test]
    fn a_visited_case_or_repeat_cannot_mask_a_skipped_binding() {
        let mut study = Study {
            bindings: BTreeSet::from([("analysis".into(), "analyze".into())]),
            selection: json!({"scope":"workflow"}),
            baseline: json!({}),
            objectives: objectives(&json!({})).unwrap(),
            repeats: 1,
        };
        let cases = [
            json!({"id":"battery","checks":[{"path":"","exists":true}]}),
            json!({"id":"grid","checks":[{"path":"","exists":true}]}),
        ];
        let visited = json!({"status":"success","output":{"answer":"evidence"},
            "calls":[{"agent":"analysis","call":"analyze","status":"complete"}]});
        let skipped = json!({"status":"success","output":{"answer":"evidence"},
            "calls":[{"agent":"research","call":"gather","status":"complete"}]});
        let pairing = statistics::Pairing::new("unit", &json!("dataset"), 0);
        let policy = crate::core::EvaluationPolicy::default();
        let pairs = |case: &Value, repeat| {
            if pairing.candidate_first(case, repeat) {
                [skipped.clone(), visited.clone()]
            } else {
                [visited.clone(), skipped.clone()]
            }
        };

        let score = study
            .score_pair(
                &mut [visited.clone(), visited.clone()]
                    .into_iter()
                    .chain(pairs(&cases[1], 0))
                    .map(Ok),
                &cases,
                true,
                &pairing,
                &policy,
            )
            .unwrap();
        assert_eq!(score["eligible"], false);
        assert_eq!(score["trials"][1]["case"], "grid");
        assert!(reports_unvisited(&score["trials"][1]));

        study.repeats = 2;
        let score = study
            .score_pair(
                &mut [visited.clone(), visited.clone()]
                    .into_iter()
                    .chain(pairs(&cases[0], 1))
                    .map(Ok),
                &cases[..1],
                true,
                &pairing,
                &policy,
            )
            .unwrap();
        assert_eq!(score["eligible"], false);
        assert_eq!(score["trials"][1]["repeat"], 2);
        assert!(reports_unvisited(&score["trials"][1]));
    }
}
