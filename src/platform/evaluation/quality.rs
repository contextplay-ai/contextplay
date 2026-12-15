//! Configured quality and independence checks for release evidence.

use super::*;

pub(super) fn check_edits(store: &Store, dimensions: &Value, exceptional: bool) -> Result<()> {
    let policy = &store.service.config.platform.evaluation;
    let choices = dimensions
        .as_array()
        .ok_or_else(|| invalid("Supply matrix dimensions"))?;
    if choices.len() > policy.max_edit_dimensions {
        return Err(Error::new(
            "POLICY_DENIED",
            "The number of edited dimensions exceeds the configured policy",
        ));
    }
    for choice in choices {
        let path = parse_pointer(required_str(choice, "path")?)?;
        if !exceptional
            && !policy.allowed_edit_paths.is_empty()
            && !policy.allowed_edit_paths.iter().any(|allowed| {
                parse_pointer(allowed).is_ok_and(|rule| {
                    rule.len() == path.len()
                        && rule
                            .iter()
                            .zip(&path)
                            .all(|(pattern, part)| pattern == "*" || pattern == part)
                })
            })
        {
            return Err(Error::new(
                "POLICY_DENIED",
                "A matrix dimension is outside the configured edit scope",
            ));
        }
    }
    Ok(())
}

pub(super) fn input_readiness(
    store: &Store,
    development: &[Value],
    selection: Option<&[Value]>,
    holdout: &[Value],
) -> Vec<&'static str> {
    let policy = &store.service.config.platform.evaluation;
    let grouped = independent_groups(holdout);
    let mut reasons = Vec::new();
    if grouped < policy.min_independent_groups {
        reasons.push("INSUFFICIENT_INDEPENDENT_GROUPS");
    }
    if !holdout.iter().all(meaningful_labels) {
        reasons.push("INSUFFICIENT_LABELS");
    }
    if policy.required_slices.iter().any(|(slice, policy)| {
        holdout
            .iter()
            .filter(|case| case["slice"] == slice.as_str())
            .count()
            < policy.min_cases
    }) {
        reasons.push("INSUFFICIENT_SLICE_COVERAGE");
    }
    if policy.require_temporal_order {
        let development = timestamps(development);
        let holdout = timestamps(holdout);
        let valid = match (development, selection.map(timestamps), holdout) {
            (Some((_, last)), None, Some((first, _))) => last < first,
            (
                Some((_, last)),
                Some(Some((first_selection, last_selection))),
                Some((first_holdout, _)),
            ) => last < first_selection && last_selection < first_holdout,
            _ => false,
        };
        if !valid {
            reasons.push("TEMPORAL_SPLIT_UNVERIFIED");
        }
    }
    reasons
}

pub(super) fn independent_groups(cases: &[Value]) -> usize {
    let named = cases
        .iter()
        .filter_map(|case| case["group"].as_str())
        .collect::<BTreeSet<_>>();
    named.len().max(usize::from(!cases.is_empty()))
}

fn timestamps(cases: &[Value]) -> Option<(u64, u64)> {
    let times = cases
        .iter()
        .map(|case| case["observed_at"].as_u64())
        .collect::<Option<Vec<_>>>()?;
    Some((*times.iter().min()?, *times.iter().max()?))
}

fn meaningful_labels(case: &Value) -> bool {
    case["checks"].as_array().is_some_and(|checks| {
        checks.iter().any(|check| {
            check.get("equals").is_some()
                || check.get("contains").is_some()
                || check.get("excludes").is_some()
                || check["exists"] == false
        })
    })
}

pub(super) fn reserve_holdout(store: &Store, cases: &[Value]) -> Result<bool> {
    let limit = store
        .service
        .config
        .platform
        .evaluation
        .max_holdout_uses_per_case;
    if limit == 0 {
        return Ok(true);
    }
    let mut uses = Vec::new();
    for case in cases {
        let id = digest(&case["input"]);
        let record = store.optional("holdout_usage", &id)?;
        let previous = record
            .as_ref()
            .and_then(|item| item["count"].as_u64())
            .unwrap_or(0);
        if previous >= limit as u64 {
            return Ok(false);
        }
        uses.push((record.is_some(), json!({"id":id,"count":previous+1})));
    }
    for (existing, usage) in uses {
        if existing {
            store.replace("holdout_usage", &usage)?;
        } else {
            store.put("holdout_usage", &usage)?;
        }
    }
    Ok(true)
}

pub(super) fn slices_pass(store: &Store, slice_metrics: &Value) -> bool {
    store
        .service
        .config
        .platform
        .evaluation
        .required_slices
        .iter()
        .all(|(slice, rule)| {
            slice_metrics[slice]["cases"]
                .as_u64()
                .is_some_and(|count| count >= rule.min_cases as u64)
                && slice_metrics[slice]["quality"]
                    .as_f64()
                    .is_some_and(|value| value >= rule.min_quality)
        })
}
