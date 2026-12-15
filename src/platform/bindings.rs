//! Governed public names for immutable registered agent/call pairs.
use super::*;
use crate::GovernanceRoster;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

const RECORD: &str = "binding-directory";
const MAX_WIRE_INTEGER: u64 = 9_007_199_254_740_991;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Directory {
    id: String,
    generation: u64,
    items: BTreeMap<String, Entry>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    archives: BTreeMap<String, Archive>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    target: String,
    call: String,
    #[serde(default)]
    activated: Option<Window>,
    #[serde(default)]
    retired: Option<Window>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Window {
    activate_at: u64,
    sunset_at: u64,
    proposal: String,
    proposal_digest: String,
    expected_generation: u64,
    generation: u64,
    authority: Pin,
    decisions: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Archive {
    archived_at: u64,
    proposal: String,
    proposal_digest: String,
    expected_generation: u64,
    generation: u64,
    authority: Pin,
    decisions: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Pin {
    epoch: u64,
    policy_sha256: String,
}

impl From<&GovernanceRoster> for Pin {
    fn from(roster: &GovernanceRoster) -> Self {
        Self {
            epoch: roster.epoch,
            policy_sha256: roster.policy_sha256.clone(),
        }
    }
}

impl Pin {
    fn permits_live(&self, roster: Option<&GovernanceRoster>) -> bool {
        roster.is_some_and(|roster| {
            roster.epoch > self.epoch
                || (roster.epoch == self.epoch && roster.policy_sha256 == self.policy_sha256)
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Proposal {
    name: String,
    new_name: String,
    reason: String,
    expected_generation: u64,
    activate_at: u64,
    sunset_at: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ArchiveProposal {
    name: String,
    reason: String,
    expected_generation: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Decision {
    proposal: String,
    proposal_digest: String,
    duty: String,
    decision: String,
}

fn storage_error() -> Error {
    Error::new("STORAGE_ERROR", "Invalid durable binding directory")
}

fn stale() -> Error {
    Error::new(
        "STALE_GENERATION",
        "The binding directory generation has changed",
    )
}

fn policy_denied() -> Error {
    Error::new(
        "POLICY_DENIED",
        "Current governed binding authority is required",
    )
}

fn authority<'a>(store: &'a Store<'_>) -> Result<&'a GovernanceRoster> {
    let roster = store
        .service
        .governance
        .as_deref()
        .filter(|_| store.team)
        .ok_or_else(policy_denied)?;
    release::governance::bootstrap(store)?;
    Ok(roster)
}

fn duty(roster: &GovernanceRoster, seat: &str, actor: &str, target: &str) -> bool {
    roster
        .duties
        .get(seat)
        .is_some_and(|actors| actors.contains(actor))
        && (seat != "binding_owner"
            || roster
                .owners
                .get(target)
                .is_some_and(|owners| owners.contains(actor)))
}

fn initial(store: &Store) -> Result<Directory> {
    let mut items = BTreeMap::new();
    for agent in store.workflow["discovery"]["agents"]
        .as_array()
        .ok_or_else(storage_error)?
    {
        let target = identifier(required_str(agent, "id")?)?;
        for call in agent["calls"].as_array().ok_or_else(storage_error)? {
            let call = identifier(required_str(call, "id")?)?;
            items.insert(
                format!("{target}/{call}"),
                Entry {
                    target: target.to_owned(),
                    call: call.to_owned(),
                    activated: None,
                    retired: None,
                },
            );
        }
    }
    Ok(Directory {
        id: "public".into(),
        generation: 1,
        items,
        archives: BTreeMap::new(),
    })
}

fn saved_directory(store: &Store) -> Result<Option<Directory>> {
    store
        .optional(RECORD, "public")?
        .map(|record| serde_json::from_value(record).map_err(|_| storage_error()))
        .transpose()
}

fn load(store: &Store) -> Result<Directory> {
    saved_directory(store)?.map_or_else(|| initial(store), Ok)
}

fn public_name(value: &str) -> Result<&str> {
    if let Some((target, call)) = value.split_once('/') {
        identifier(target)?;
        identifier(call)?;
        Ok(value)
    } else {
        identifier(value)
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Status {
    Active,
    Reserved,
    Deprecated,
    Retired,
    Unavailable,
}

impl Status {
    fn name(&self) -> &'static str {
        match self {
            Self::Active => "active",
            Self::Reserved => "reserved",
            Self::Deprecated => "deprecated",
            Self::Retired => "retired",
            Self::Unavailable => "unavailable",
        }
    }
}

impl Entry {
    fn canonical(&self) -> String {
        format!("{}/{}", self.target, self.call)
    }

    fn status(&self, at: u64, roster: Option<&GovernanceRoster>) -> Status {
        if self
            .retired
            .as_ref()
            .is_some_and(|window| at >= window.sunset_at)
        {
            return Status::Retired;
        }
        if self
            .activated
            .iter()
            .chain(self.retired.iter())
            .any(|window| !window.authority.permits_live(roster))
        {
            return Status::Unavailable;
        }
        if self
            .activated
            .as_ref()
            .is_some_and(|window| at < window.activate_at)
        {
            return Status::Reserved;
        }
        if self
            .retired
            .as_ref()
            .is_some_and(|window| at >= window.activate_at)
        {
            Status::Deprecated
        } else {
            Status::Active
        }
    }

    fn public(&self, name: &str, at: u64, roster: Option<&GovernanceRoster>) -> Value {
        let window = self.retired.as_ref().or(self.activated.as_ref());
        json!({"name":name,"target":self.target,"call":self.call,"status":self.status(at,roster).name(),
            "activate_at":window.map(|window|window.activate_at),
            "sunset_at":self.retired.as_ref().map(|window|window.sunset_at),
            "proposal":window.map(|window|window.proposal.as_str()),
            "proposal_digest":window.map(|window|window.proposal_digest.as_str())})
    }
}

fn live_roster<'a>(store: &'a Store<'_>) -> Option<&'a GovernanceRoster> {
    store.service.governance.as_deref().filter(|_| store.team)
}

/// Read the public binding directory without proposal reasons or approval actors.
pub(super) fn directory(store: &Store) -> Result<Value> {
    let current = load(store)?;
    let at = now();
    let roster = live_roster(store);
    let items: Vec<_> = current
        .items
        .iter()
        .map(|(name, entry)| public_entry(&current, name, entry, at, roster))
        .collect();
    Ok(json!({"generation":current.generation,"items":items}))
}

fn public_entry(
    current: &Directory,
    name: &str,
    entry: &Entry,
    at: u64,
    roster: Option<&GovernanceRoster>,
) -> Value {
    let mut result = entry.public(name, at, roster);
    if let Some(archive) = current.archives.get(&entry.canonical()) {
        let retired_before_archive = entry
            .retired
            .as_ref()
            .is_some_and(|window| window.sunset_at <= archive.archived_at);
        result["status"] = json!(if retired_before_archive {
            "retired"
        } else {
            "archived"
        });
        result["archived_at"] = json!(archive.archived_at);
        result["archive"] = json!({
            "proposal":archive.proposal,"proposal_digest":archive.proposal_digest,
            "generation":archive.generation,"expected_generation":archive.expected_generation,
            "authority_epoch":archive.authority.epoch,"decisions":archive.decisions,
        });
    }
    result
}

/// Return all canonically archived bindings, including in a non-governed reader.
pub(super) fn archived(store: &Store) -> Result<BTreeSet<String>> {
    Ok(saved_directory(store)?
        .into_iter()
        .flat_map(|directory| directory.archives.into_keys())
        .collect())
}

/// Resolve a public name without changing the underlying canonical call.
pub(super) fn resolve(store: &Store, name: &str) -> Result<Value> {
    public_name(name)?;
    let current = load(store)?;
    let entry = named_entry(&current, name)?;
    let at = now();
    let roster = live_roster(store);
    match entry.status(at, roster) {
        Status::Active | Status::Deprecated => {
            if entry.activated.is_some() || entry.retired.is_some() {
                authority(store)?;
            }
            let mut item = entry.public(name, at, roster);
            item["generation"] = json!(current.generation);
            Ok(item)
        }
        Status::Retired => Err(Error::new(
            "BINDING_RETIRED",
            "The public binding name has retired",
        )),
        Status::Reserved => Err(Error::new(
            "BINDING_NOT_ACTIVE",
            "The public binding name has not activated",
        )),
        Status::Unavailable => Err(policy_denied()),
    }
}

fn named_entry<'a>(current: &'a Directory, name: &str) -> Result<&'a Entry> {
    let entry = current.items.get(name).ok_or_else(missing)?;
    if current.archives.contains_key(&entry.canonical()) {
        return Err(Error::new(
            "BINDING_ARCHIVED",
            "The binding has been permanently archived",
        ));
    }
    Ok(entry)
}

fn active_binding<'a>(
    current: &'a Directory,
    name: &str,
    at: u64,
    roster: &GovernanceRoster,
) -> Result<&'a Entry> {
    let entry = named_entry(current, name)?;
    if entry.retired.is_some()
        || entry.status(at, Some(roster)) != Status::Active
        || entry
            .activated
            .as_ref()
            .is_some_and(|window| at < window.sunset_at)
    {
        return Err(Error::new(
            "CONFLICT",
            "The public name is reserved or its binding has an overlapping migration",
        ));
    }
    Ok(entry)
}

fn available<'a>(
    current: &'a Directory,
    old: &str,
    new: &str,
    at: u64,
    roster: &GovernanceRoster,
) -> Result<&'a Entry> {
    let original = active_binding(current, old, at, roster)?;
    if current.items.contains_key(new) {
        return Err(Error::new(
            "CONFLICT",
            "The new public name is already reserved",
        ));
    }
    Ok(original)
}

/// Propose a rename for one immutable call. A proposal does not reserve or activate a name.
pub(super) fn propose(store: &Store, input: Value) -> Result<Value> {
    let roster = authority(store)?;
    let proposal: Proposal = serde_json::from_value(input)
        .map_err(|_| invalid("Supply the complete binding rename request"))?;
    public_name(&proposal.name)?;
    identifier(&proposal.new_name)?;
    let at = now();
    let expires_at = proposal
        .activate_at
        .min(at.saturating_add(store.service.config.platform.review_seconds));
    if proposal.reason.trim().is_empty()
        || proposal.reason.len() > 1024
        || proposal.activate_at <= at
        || proposal.sunset_at <= proposal.activate_at
        || proposal.sunset_at > MAX_WIRE_INTEGER
        || expires_at <= at
    {
        return Err(invalid(
            "Supply a concise reason, a future activation, and a later sunset",
        ));
    }
    let current = load(store)?;
    if proposal.expected_generation != current.generation {
        return Err(stale());
    }
    let entry = available(&current, &proposal.name, &proposal.new_name, at, roster)?;
    if !duty(roster, "editor", store.actor, "") {
        return Err(policy_denied());
    }
    let mut record = json!({
        "id":new_id(),"project":store.project,"workflow":store.id,
        "workflow_digest":store.workflow["discovery"]["workflow_digest"],
        "authority":Pin::from(roster),"actor":store.actor,"reason":proposal.reason,
        "generation":current.generation,"expected_generation":proposal.expected_generation,
        "name":proposal.name,"new_name":proposal.new_name,"target":entry.target,"call":entry.call,
        "created_at":at,"activate_at":proposal.activate_at,"sunset_at":proposal.sunset_at,
        "expires_at":expires_at,"status":"pending"
    });
    record["proposal_digest"] = json!(digest(&record));
    store.service.require_current_until_commit(expires_at);
    store.put("binding-renames", &record)?;
    Ok(record)
}

/// Propose permanent archive of one currently active public binding.
pub(super) fn propose_archive(store: &Store, input: Value) -> Result<Value> {
    let roster = authority(store)?;
    if !duty(roster, "editor", store.actor, "") || !duty(roster, "binding_archive", store.actor, "")
    {
        return Err(policy_denied());
    }
    let proposal: ArchiveProposal = serde_json::from_value(input)
        .map_err(|_| invalid("Supply the complete binding archive request"))?;
    public_name(&proposal.name)?;
    let at = now();
    let expires_at = at.saturating_add(store.service.config.platform.review_seconds);
    if proposal.reason.trim().is_empty() || proposal.reason.len() > 1024 || expires_at <= at {
        return Err(invalid(
            "Supply a concise reason for permanently archiving this binding",
        ));
    }
    let current = load(store)?;
    if proposal.expected_generation != current.generation {
        return Err(stale());
    }
    let entry = active_binding(&current, &proposal.name, at, roster)?;
    let mut record = json!({
        "id":new_id(),"operation":"archive","project":store.project,"workflow":store.id,
        "workflow_digest":store.workflow["discovery"]["workflow_digest"],
        "authority":Pin::from(roster),"actor":store.actor,"reason":proposal.reason,
        "generation":current.generation,"expected_generation":proposal.expected_generation,
        "name":proposal.name,"target":entry.target,"call":entry.call,
        "created_at":at,"expires_at":expires_at,"status":"pending"
    });
    record["proposal_digest"] = json!(digest(&record));
    store.service.require_current_until_commit(expires_at);
    store.put("binding-archives", &record)?;
    Ok(record)
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn proposal_digest(proposal: &Value) -> Result<String> {
    let mut value = proposal.clone();
    value
        .as_object_mut()
        .ok_or_else(storage_error)?
        .remove("proposal_digest");
    Ok(digest(&value))
}

fn decision_id(proposal: &str, seat: &str, action: &str) -> String {
    digest(
        &json!({"format":"contextplay-binding-decision-v1","proposal":proposal,"duty":seat,"decision":action}),
    )
}

fn decisions_for(store: &Store, proposal: &str) -> Result<Vec<Value>> {
    let mut decisions = Vec::new();
    for seat in ["binding_owner", "reviewer"] {
        for action in ["approve", "reject"] {
            if let Some(record) =
                store.optional("binding-decisions", &decision_id(proposal, seat, action))?
            {
                decisions.push(record);
            }
        }
    }
    Ok(decisions)
}

fn install(
    directory: &mut Directory,
    previous: Entry,
    proposal: &Value,
    decisions: Vec<String>,
    pin: Pin,
) -> Result<()> {
    let name = required_str(proposal, "name")?;
    let new_name = required_str(proposal, "new_name")?;
    let generation = directory
        .generation
        .checked_add(1)
        .ok_or_else(storage_error)?;
    let window = Window {
        activate_at: proposal["activate_at"].as_u64().ok_or_else(storage_error)?,
        sunset_at: proposal["sunset_at"].as_u64().ok_or_else(storage_error)?,
        proposal: required_str(proposal, "id")?.to_owned(),
        proposal_digest: required_str(proposal, "proposal_digest")?.to_owned(),
        expected_generation: directory.generation,
        generation,
        authority: pin,
        decisions,
    };
    directory.items.insert(
        new_name.to_owned(),
        Entry {
            target: previous.target.clone(),
            call: previous.call.clone(),
            activated: Some(window.clone()),
            retired: None,
        },
    );
    directory.items.insert(
        name.to_owned(),
        Entry {
            retired: Some(window),
            ..previous
        },
    );
    directory.generation = generation;
    Ok(())
}

fn install_archive(
    directory: &mut Directory,
    canonical: String,
    proposal: &Value,
    decisions: Vec<String>,
    authority: Pin,
    archived_at: u64,
) -> Result<()> {
    let generation = directory
        .generation
        .checked_add(1)
        .ok_or_else(storage_error)?;
    let archive = Archive {
        archived_at,
        authority,
        decisions,
        proposal: required_str(proposal, "id")?.to_owned(),
        proposal_digest: required_str(proposal, "proposal_digest")?.to_owned(),
        expected_generation: directory.generation,
        generation,
    };
    directory.archives.insert(canonical, archive);
    directory.generation = generation;
    Ok(())
}

fn independent_or_withdrawing(
    first_actor: &str,
    first_duty: &str,
    actor: &str,
    body: &Decision,
) -> bool {
    let same_actor = first_actor == actor;
    let same_duty = first_duty == body.duty;
    (!same_actor && !same_duty) || (same_actor && same_duty && body.decision == "reject")
}

/// Record an independent decision. The second current approval commits the directory schedule.
pub(super) fn decide(store: &Store, input: Value) -> Result<Value> {
    let roster = authority(store)?;
    let body: Decision = serde_json::from_value(input)
        .map_err(|_| invalid("Supply the complete binding decision request"))?;
    if !matches!(body.duty.as_str(), "binding_owner" | "reviewer")
        || !matches!(body.decision.as_str(), "approve" | "reject")
        || !valid_digest(&body.proposal_digest)
    {
        return Err(invalid(
            "Supply a binding owner or reviewer decision and a proposal digest",
        ));
    }
    let pin = Pin::from(roster);
    let id = identifier(&body.proposal)?;
    let (proposal, archiving) = if let Some(proposal) = store.optional("binding-renames", id)? {
        (proposal, false)
    } else {
        (store.get("binding-archives", id)?, true)
    };
    if proposal["proposal_digest"] != body.proposal_digest
        || proposal_digest(&proposal)? != body.proposal_digest
        || (archiving && proposal["operation"] != "archive")
        || proposal["authority"] != json!(pin)
        || proposal["project"] != store.project
        || proposal["workflow"] != store.id
        || proposal["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
    {
        return Err(Error::new(
            "STALE_PLAN",
            "The proposal authority or digest has changed",
        ));
    }
    let at = now();
    let expires_at = proposal["expires_at"].as_u64().ok_or_else(storage_error)?;
    if expires_at <= at
        || (!archiving
            && proposal["activate_at"]
                .as_u64()
                .is_none_or(|time| time <= at))
    {
        return Err(Error::new("STALE_PLAN", "The binding proposal expired"));
    }
    let mut current = load(store)?;
    if proposal["expected_generation"] != current.generation {
        return Err(stale());
    }
    let name = required_str(&proposal, "name")?;
    let entry = if archiving {
        active_binding(&current, name, at, roster)?
    } else {
        available(
            &current,
            name,
            required_str(&proposal, "new_name")?,
            at,
            roster,
        )?
    }
    .clone();
    if proposal["target"] != entry.target || proposal["call"] != entry.call {
        return Err(storage_error());
    }
    let proposer = required_str(&proposal, "actor")?;
    let canonical = entry.canonical();
    if proposer == store.actor
        || !duty(roster, "editor", proposer, "")
        || (archiving && !duty(roster, "binding_archive", proposer, ""))
        || !duty(roster, &body.duty, store.actor, &canonical)
    {
        return Err(policy_denied());
    }
    let previous = decisions_for(store, &body.proposal)?;
    if previous.len() > 1
        || previous
            .first()
            .is_some_and(|decision| decision["decision"] == "reject")
    {
        return Err(Error::new(
            "CONFLICT",
            "The binding proposal already has a final decision",
        ));
    }
    let record_id = decision_id(&body.proposal, &body.duty, &body.decision);
    let mut status = if body.decision == "reject" {
        "rejected"
    } else {
        "pending"
    };
    if let Some(first) = previous.first() {
        let first_actor = required_str(first, "actor")?;
        let first_duty = required_str(first, "duty")?;
        if !independent_or_withdrawing(first_actor, first_duty, store.actor, &body) {
            return Err(policy_denied());
        }
        if body.decision == "approve" {
            if first_actor == proposer
                || !matches!(first_duty, "reviewer" | "binding_owner")
                || !duty(roster, first_duty, first_actor, &canonical)
                || first["proposal_digest"] != body.proposal_digest
            {
                return Err(policy_denied());
            }
            let approvals = vec![required_str(first, "id")?.to_owned(), record_id.clone()];
            if archiving {
                install_archive(
                    &mut current,
                    canonical,
                    &proposal,
                    approvals,
                    pin.clone(),
                    at,
                )?;
            } else {
                install(&mut current, entry, &proposal, approvals, pin.clone())?;
            }
            status = "approved";
        }
    }
    let mut record = json!({
        "id":record_id,"proposal":body.proposal,"proposal_digest":body.proposal_digest,
        "actor":store.actor,"duty":body.duty,"decision":body.decision,"status":status,
        "expected_generation":proposal["expected_generation"],"generation":current.generation,
        "created_at":at,"expires_at":expires_at
    });
    store.service.require_current_until_commit(expires_at);
    if archiving {
        record["operation"] = json!("archive");
        if status == "approved" {
            record["archived_at"] = json!(at);
        }
    }
    store.put("binding-decisions", &record)?;
    if status == "approved" {
        let value = json!(current);
        if store.optional(RECORD, "public")?.is_some() {
            store.replace(RECORD, &value)?;
        } else {
            store.put(RECORD, &value)?;
        }
    }
    Ok(record)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn roster(epoch: u64) -> GovernanceRoster {
        GovernanceRoster {
            duties: BTreeMap::new(),
            owners: BTreeMap::new(),
            epoch,
            policy_sha256: format!("{epoch:064x}"),
            followup_seconds: 900,
            exception_seconds: 0,
            catalog: Default::default(),
        }
    }

    fn canonical() -> Entry {
        Entry {
            target: "writer".into(),
            call: "title".into(),
            activated: None,
            retired: None,
        }
    }

    #[test]
    fn approved_names_are_fenced_at_exact_boundaries_and_survive_rotation() {
        let live = roster(1);
        let mut directory = Directory {
            id: "public".into(),
            generation: 1,
            items: [("writer/title".into(), canonical())].into(),
            archives: BTreeMap::new(),
        };
        install(
            &mut directory,
            canonical(),
            &json!({
                "name":"writer/title","new_name":"article-title","activate_at":100,"sunset_at":120,
                "id":"fixture","proposal_digest":"a".repeat(64)
            }),
            vec!["owner".into(), "reviewer".into()],
            Pin::from(&live),
        )
        .unwrap();
        let old = &directory.items["writer/title"];
        let new = &directory.items["article-title"];
        for (now, old_state, new_state) in [
            (99, Status::Active, Status::Reserved),
            (100, Status::Deprecated, Status::Active),
            (119, Status::Deprecated, Status::Active),
            (120, Status::Retired, Status::Active),
        ] {
            assert_eq!(old.status(now, Some(&live)), old_state);
            assert_eq!(new.status(now, Some(&live)), new_state);
        }
        let rotated = roster(2);
        assert_eq!(new.status(120, Some(&rotated)), Status::Active);
        assert_eq!(new.status(120, None), Status::Unavailable);
        let mut wrong = live.clone();
        wrong.policy_sha256 = "e".repeat(64);
        assert_eq!(new.status(120, Some(&wrong)), Status::Unavailable);
        assert_eq!(
            old.public("writer/title", 99, Some(&live))["sunset_at"],
            120
        );
        assert!(new.public("article-title", 100, Some(&live))["sunset_at"].is_null());
        assert_eq!(old.target, new.target);
        assert_eq!(old.call, new.call);
        assert_eq!(directory.generation, 2);
        assert!(available(&directory, "article-title", "another-name", 119, &live).is_err());
        assert!(available(&directory, "article-title", "writer/title", 120, &live).is_err());
        assert!(available(&directory, "article-title", "another-name", 120, &live).is_ok());
    }

    #[test]
    fn only_the_first_approver_can_withdraw_that_pending_seat() {
        let mut decision = Decision {
            proposal: "fixture".into(),
            proposal_digest: "a".repeat(64),
            duty: "binding_owner".into(),
            decision: "reject".into(),
        };
        assert!(independent_or_withdrawing(
            "owner",
            "binding_owner",
            "owner",
            &decision
        ));
        assert!(!independent_or_withdrawing(
            "owner",
            "binding_owner",
            "another-owner",
            &decision
        ));
        assert_ne!(
            decision_id("fixture", "binding_owner", "approve"),
            decision_id("fixture", "binding_owner", "reject")
        );
        decision.duty = "reviewer".into();
        assert!(!independent_or_withdrawing(
            "owner",
            "binding_owner",
            "owner",
            &decision
        ));
        assert!(independent_or_withdrawing(
            "owner",
            "binding_owner",
            "reviewer",
            &decision
        ));
        decision.decision = "approve".into();
        assert!(independent_or_withdrawing(
            "owner",
            "binding_owner",
            "reviewer",
            &decision
        ));
    }

    #[test]
    fn archive_persists_for_every_name_but_preserves_retired_status() {
        let live = roster(1);
        let mut directory: Directory = serde_json::from_value(json!({
            "id":"public","generation":1,"items":{"writer/title":canonical()}
        }))
        .unwrap();
        assert!(directory.archives.is_empty());
        assert!(
            serde_json::to_value(&directory)
                .unwrap()
                .get("archives")
                .is_none()
        );
        install(
            &mut directory,
            canonical(),
            &json!({
                "name":"writer/title","new_name":"headline","activate_at":100,"sunset_at":120,
                "id":"rename","proposal_digest":"a".repeat(64)
            }),
            vec!["owner".into(), "reviewer".into()],
            Pin::from(&live),
        )
        .unwrap();
        assert!(active_binding(&directory, "headline", 119, &live).is_err());
        let key = active_binding(&directory, "headline", 120, &live)
            .unwrap()
            .canonical();
        install_archive(
            &mut directory,
            key,
            &json!({
                "id":"archive","proposal_digest":"b".repeat(64),"reason":"private reason"
            }),
            vec!["owner".into(), "reviewer".into()],
            Pin::from(&live),
            120,
        )
        .unwrap();
        let saved: Directory =
            serde_json::from_value(serde_json::to_value(directory).unwrap()).unwrap();
        assert_eq!(saved.generation, 3);
        for name in ["writer/title", "headline"] {
            assert_eq!(
                named_entry(&saved, name).unwrap_err().code,
                "BINDING_ARCHIVED"
            );
            let value = public_entry(&saved, name, &saved.items[name], 120, None);
            assert_eq!(value["archived_at"], 120);
            assert_eq!(value["archive"]["expected_generation"], 2);
            assert_eq!(value["archive"]["generation"], 3);
            assert_eq!(
                value["status"],
                if name == "writer/title" {
                    "retired"
                } else {
                    "archived"
                }
            );
            assert!(!value.to_string().contains("private reason"));
        }
        assert_eq!(
            saved.archives.keys().collect::<Vec<_>>(),
            vec!["writer/title"]
        );
    }
}
