//! Reject contradictory evidence. Retain incomplete streams without filling gaps.
use super::*;

fn attempt(rows: &[&Record]) -> Result<(Value, bool)> {
    let first = rows[0];
    let mut next = 1;
    let mut gaps = Vec::new();
    let mut terminal = None;
    let mut start = false;
    let mut complete_fidelity = true;
    for row in rows {
        let event = &row.event;
        if row.producer != first.producer
            || event.boundary != first.event.boundary
            || event.policy != first.event.policy
            || event.seq < next
            || terminal.is_some()
            || (event.seq == 1) != (event.kind == "request")
        {
            return Err(conflict());
        }
        if event.seq > next {
            gaps.push([next, event.seq - 1]);
        }
        next = event.seq + 1;
        complete_fidelity &= event.fidelity == "complete";
        if event.kind == "request" {
            start = true;
        }
        if let Some(deadline) = row.late_until {
            if rows
                .iter()
                .any(|other| other.revision > row.revision && other.accepted_at >= deadline)
            {
                return Err(Error::new(
                    "TRACE_WINDOW_CLOSED",
                    "The late fragment window has closed",
                ));
            }
            terminal = Some(event.kind.as_str());
        }
    }
    let contiguous = start && terminal.is_some() && gaps.is_empty();
    Ok((
        json!({"attempt":first.event.attempt,"producer":first.producer,"boundary":first.event.boundary,
        "policy":first.event.policy,"events":rows.iter().map(|r|&r.event.id).collect::<Vec<_>>(),
        "has_request":start,"missing_ranges":gaps,"terminal":terminal,"sequence_complete":contiguous,
        "response_complete":contiguous && complete_fidelity && terminal==Some("complete")}),
        contiguous,
    ))
}

#[derive(Default)]
struct Invocation<'a> {
    parents: BTreeSet<&'a str>,
    attempts: BTreeMap<u32, Vec<&'a Record>>,
    children: BTreeSet<&'a str>,
    pending: usize,
    binding: Option<&'a str>,
}

pub(super) fn project(run: &str, revision: u64, records: &[Record]) -> Result<Value> {
    let mut calls = BTreeMap::<&str, Invocation>::new();
    let version = &records.first().ok_or_else(missing)?.workflow_version;
    for row in records {
        if &row.workflow_version != version {
            return Err(conflict());
        }
        let event = &row.event;
        let call = calls.entry(&event.invocation).or_default();
        let parents = event
            .parents
            .iter()
            .map(String::as_str)
            .collect::<BTreeSet<_>>();
        if !call.attempts.is_empty()
            && (call.parents != parents || call.binding != row.binding.as_deref())
        {
            return Err(conflict());
        }
        call.parents = parents;
        call.binding = row.binding.as_deref();
        call.attempts.entry(event.attempt).or_default().push(row);
    }
    // Bound unresolved links too. Otherwise many missing parents could evade
    // the fan-out check until the next batch introduces their shared ancestor.
    let mut fanout = BTreeMap::new();
    for parent in calls.values().flat_map(|c| c.parents.iter()) {
        let count = fanout.entry(*parent).or_insert(0usize);
        *count += 1;
        if *count > 512 {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "Trace exceeds graph fan-out limit",
            ));
        }
    }
    if fanout.values().sum::<usize>() > 8192 {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Trace exceeds graph edge limit",
        ));
    }
    let mut missing = BTreeSet::new();
    let mut ready = BTreeSet::new();
    let mut edges = Vec::new();
    let ids = calls.keys().copied().collect::<Vec<_>>();
    for id in ids {
        for parent in calls[id].parents.clone() {
            if let Some(ancestor) = calls.get_mut(parent) {
                ancestor.children.insert(id);
                calls.get_mut(id).unwrap().pending += 1;
                edges.push(json!({"from":parent,"to":id}));
            } else {
                missing.insert(parent);
            }
        }
        if calls[id].pending == 0 {
            ready.insert(id);
        }
    }
    let mut nodes = Vec::new();
    let mut complete = missing.is_empty() && !calls.is_empty();
    let mut outcome = "complete";
    while let Some(id) = ready.pop_first() {
        let call = calls.remove(id).expect("ready invocation");
        let mut attempts = Vec::new();
        let mut next = 1;
        let mut missing_attempts = Vec::new();
        for (number, mut rows) in call.attempts {
            if number > next {
                missing_attempts.push([next, number - 1]);
                complete = false;
            }
            next = number + 1;
            rows.sort_unstable_by_key(|r| r.event.seq);
            let (view, contiguous) = attempt(&rows)?;
            complete &= contiguous;
            attempts.push(view);
        }
        match attempts.last().and_then(|a| a["terminal"].as_str()) {
            Some("failed") => outcome = "failed",
            Some("cancelled") if outcome != "failed" => outcome = "cancelled",
            _ => {}
        }
        nodes.push(json!({"id":id,"binding":call.binding,"parents":call.parents,"attempts":attempts,"missing_attempts":missing_attempts}));
        for child in call.children {
            let pending = &mut calls.get_mut(child).expect("dependent invocation").pending;
            *pending -= 1;
            if *pending == 0 {
                ready.insert(child);
            }
        }
    }
    if !calls.is_empty() {
        return Err(conflict());
    }
    Ok(
        json!({"id":run,"workflow_version":version,"outcome":if complete{outcome}else{"incomplete"},"protocol":"1.0","revision":revision,"event_count":records.len(),
        "nodes":nodes,"edges":edges,"missing_parents":missing,"sequence_complete":complete,
        "fidelity":"metadata","replay_eligible":false}),
    )
}
