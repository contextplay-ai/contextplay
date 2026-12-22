//! Serialize changes to a project and atomically publish the encrypted object reference.
use super::*;
use std::collections::BTreeSet;
use tokio::fs as disk;

#[path = "snapshots.rs"]
mod snapshots;

/// The byte count is taken from the bounded HTTP body before JSON parsing.
/// Queued jobs have no collector route and never inherit an upload allowance.
pub(super) enum Origin<'a> {
    Http(usize),
    Kit(kit::Operation),
    Worker(&'a jobs::Claim),
}

impl Team {
    /// Persist observed eligibility changes independently of a rejected or rolled-back operation.
    ///
    /// The caller holds the scope's project lock. The authority table has no project-row
    /// foreign key, so its commit neither waits on nor publishes the application's state.
    async fn review_epoch(
        &self,
        tx: &Transaction<'_>,
        access: &Access,
        workflow: &str,
        roster: &Option<BTreeSet<String>>,
    ) -> Result<String> {
        let digest = Self::review_roster_digest(access, roster)?;
        if let Some(row) = tx.query_opt(
            "SELECT epoch FROM cp_review_epochs WHERE scope=$1 AND workflow=$2 AND roster_sha256=$3",
            &[&access.scope, &workflow, &digest],
        ).await? {
            return Ok(row.get(0));
        }
        // The outer scoped session retains placement while this write commits.
        self.check_placement(tx, &access.scope).await?;
        let db = self.control_db().await?;
        let epoch = Uuid::new_v4().to_string();
        db.execute(
            "INSERT INTO cp_review_epochs(scope,workflow,roster_sha256,epoch) VALUES($1,$2,$3,$4)
             ON CONFLICT(scope,workflow) DO UPDATE SET roster_sha256=excluded.roster_sha256,epoch=excluded.epoch",
            &[&access.scope, &workflow, &digest, &epoch],
        ).await?;
        Ok(epoch)
    }

    fn review_roster_digest(access: &Access, roster: &Option<BTreeSet<String>>) -> Result<Vec<u8>> {
        Ok(Sha256::digest(serde_json::to_vec(&(access.identity.is_some(), roster))?).to_vec())
    }

    async fn review_epoch_changed(
        &self,
        tx: &Transaction<'_>,
        access: &Access,
        workflow: &str,
        issued: &Option<String>,
    ) -> Result<bool> {
        let Some(issued) = issued else {
            return Ok(false);
        };
        let roster = self.reviewers(&access.scope, workflow).await;
        Ok(&self.review_epoch(tx, access, workflow, &roster).await? != issued)
    }

    /// Check the source grant and persist a denied grant's impact on enrolled reviewers.
    pub(super) async fn source_permitted(
        &self,
        tx: &Transaction<'_>,
        access: &Access,
        workflow: &str,
    ) -> Result<bool> {
        let Some(policy) = self.grants().await else {
            return Ok(true);
        };
        if policy.permits(self, access, workflow) {
            return Ok(true);
        }
        if tx
            .query_opt(
                "SELECT 1 FROM cp_review_epochs WHERE scope=$1 AND workflow=$2",
                &[&access.scope, &workflow],
            )
            .await?
            .is_some()
        {
            // Reuse the denial's snapshot in case the operator restores access while we persist it.
            let roster = self
                .reviewers_with_grants(&access.scope, workflow, Some(&policy))
                .await;
            self.review_epoch(tx, access, workflow, &roster).await?;
        }
        Ok(false)
    }

    /// Observe static roster edits before this listener can issue a release.
    pub(super) async fn refresh_static_review_epochs(&self) -> Result<()> {
        if self.settings.federation.is_some() {
            return Ok(());
        }
        let mut scopes = BTreeSet::new();
        for access in &self.members {
            if !scopes.insert(&access.scope) || self.check_destination(&access.scope).await.is_err()
            {
                continue;
            }
            let mut db = self.scoped(&access.scope).await?;
            let mut changed = Vec::new();
            for row in db
                .query(
                    "SELECT workflow,roster_sha256 FROM cp_review_epochs WHERE scope=$1",
                    &[&access.scope],
                )
                .await?
            {
                let workflow: String = row.get(0);
                let roster = self.reviewers(&access.scope, &workflow).await;
                if row.get::<_, Vec<u8>>(1) != Self::review_roster_digest(access, &roster)? {
                    changed.push(workflow);
                }
            }
            if changed.is_empty() {
                continue;
            }
            let tx = db.transaction().await?;
            tx.query_one(
                "SELECT scope FROM cp_projects WHERE scope=$1 FOR UPDATE",
                &[&access.scope],
            )
            .await?;
            for workflow in changed {
                let roster = self.reviewers(&access.scope, &workflow).await;
                self.review_epoch(&tx, access, &workflow, &roster).await?;
            }
            self.commit_scoped(tx, &access.scope).await?;
        }
        Ok(())
    }

    /// Sweep only objects owned by configured project scopes.
    pub(super) async fn recover_snapshots(&self, db: &mut Client, scopes: &[String]) {
        if snapshots::recover(self, db, scopes).await.is_err() {
            eprintln!("ContextPlay encrypted snapshot cleanup failed");
        }
    }
}

fn placement_expired() -> Reply {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        json!({"code":"PLACEMENT_UNAVAILABLE","message":"Placement expired before publication"}),
    )
}

fn valid_score(v: &Value) -> bool {
    v["cases"].as_u64().is_some_and(|n| n > 0) && v["passed"] == v["cases"]
}

impl Team {
    /// Fence the registered operation after all SQL writes, including delayed outbox inserts.
    async fn publication_authority(
        &self,
        tx: &Transaction<'_>,
        actor: &Access,
        protected_registry: bool,
        step_up: bool,
        registry_write: Option<&str>,
        expected: Option<&contextplay::GovernanceRoster>,
    ) -> Option<Reply> {
        let inputs = if let Some(workflow) = registry_write {
            let inputs = self.roster_inputs(&actor.scope).await;
            if !self.current_catalog(workflow).await {
                return Some(authorization::revoked());
            }
            Some((workflow, inputs))
        } else {
            None
        };
        if protected_registry && !self.current(actor, step_up).await {
            return Some(authorization::revoked());
        }
        if self.check_placement(tx, &actor.scope).await.is_err() {
            return Some(placement_expired());
        }
        // No further I/O before the registry deadline and COMMIT.
        if let Some((workflow, inputs)) = inputs {
            let roster = self.effective_roster(&actor.scope, workflow, &inputs);
            if Some(&roster) != expected || !inputs.permits(self, actor, workflow) {
                return Some(authorization::revoked());
            }
            if let (Some(f), Some(session)) = (&self.settings.federation, &actor.session)
                && !SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .is_ok_and(|now| f.valid_at(session, step_up, now.as_secs()))
            {
                return Some(authorization::revoked());
            }
        }
        None
    }

    pub(super) async fn dispatch(
        self: &Arc<Self>,
        a: &Access,
        post: bool,
        path: &str,
        key: &str,
        input: &Value,
        wire_bytes: usize,
    ) -> Result<Reply> {
        if key.starts_with("job-") {
            return Ok(rejected("KEY_RESERVED", "Use a different idempotency key"));
        }
        self.execute(a, post, path, key, input, Origin::Http(wire_bytes))
            .await
    }

    pub(super) async fn execute(
        self: &Arc<Self>,
        a: &Access,
        post: bool,
        path: &str,
        key: &str,
        input: &Value,
        origin: Origin<'_>,
    ) -> Result<Reply> {
        let capture = collector::is_capture(post, path);
        let contract = if let Origin::Kit(op) = &origin {
            Some(*op)
        } else {
            None
        };
        let (claim, wire_bytes) = match origin {
            Origin::Kit(_) => (None, 0),
            Origin::Worker(job) if !capture => (Some(job), 0),
            Origin::Worker(_) => {
                return Ok(rejected(
                    "INVALID_JOB",
                    "Capture requires an authenticated upload",
                ));
            }
            Origin::Http(n) => (None, i64::try_from(n)?),
        };
        let limited = capture && self.settings.collector.enabled;
        let step_up = authorization::sensitive(post, path);
        if !self.current(a, step_up).await {
            return Ok(authorization::revoked());
        }
        if !post && let Some(workflow) = path.strip_prefix("invalidations/") {
            return self.invalidations(a, workflow, input).await;
        }
        let started = std::time::Instant::now();
        let mut db = self.scoped(&a.scope).await?;
        let detail = registry_read::detail(post, path);
        let component_impact = platform::impact_component(post, path).is_some();
        let component_revision = platform::component_revision(post, path).is_some();
        let component_read = !post
            && matches!(
                path.split('/').collect::<Vec<_>>().as_slice(),
                ["platform", "workflows", _, "component-states", _]
                    | ["platform", "workflows", _, "component-sources", _, _]
            );
        let binding_request = matches!(
            path.split('/').collect::<Vec<_>>().as_slice(),
            [
                "platform",
                "workflows",
                _,
                "bindings" | "binding-renames" | "binding-archives" | "binding-decisions",
                ..
            ]
        );
        let retention_request = retention::operation(post, path);
        let protected_registry_request = component_impact
            || component_revision
            || component_read
            || binding_request
            || retention_request.is_some();
        if self.settings.collector.enabled
            && let Some(workflow) = detail
            && let Some(reply) = self.read_registration(&mut db, a, workflow).await?
        {
            return Ok(reply);
        }
        // A cold reader starts a new transaction. Never upgrade a shared row
        // lock while another cold reader might be doing the same thing.
        let tx = db.transaction().await?;
        if !post {
            if contract == Some(kit::Operation::Status) {
                let reply = kit::status(self, &tx, a, path).await?;
                self.commit_scoped(tx, &a.scope).await?;
                return Ok(reply);
            }
            if let Some(id) = path.strip_prefix("jobs/") {
                let result = jobs::lookup(self, &tx, a, id).await?;
                self.commit_scoped(tx, &a.scope).await?;
                return Ok(result);
            }
            if path == "operations" {
                return jobs::metrics(self, &tx, &a.scope).await;
            }
        }
        if limited {
            let wait = format!("{}ms", self.settings.collector.lock_timeout_ms);
            tx.query_one("SELECT set_config('lock_timeout',$1,true)", &[&wait])
                .await?;
        }
        let object: Option<String> = match tx
            .query_one(
                if limited {
                    // Serialize captures with each other and with control writes.
                    // A payload read can still take KEY SHARE for its audit FK.
                    "SELECT object_id FROM cp_projects WHERE scope=$1 FOR NO KEY UPDATE"
                } else {
                    "SELECT object_id FROM cp_projects WHERE scope=$1 FOR UPDATE"
                },
                &[&a.scope],
            )
            .await
        {
            Ok(row) => row.get(0),
            Err(e)
                if limited
                    && e.code() == Some(&tokio_postgres::error::SqlState::LOCK_NOT_AVAILABLE) =>
            {
                tx.rollback().await?;
                return Ok(collector::busy());
            }
            Err(e) => return Err(e.into()),
        };
        if limited {
            tx.batch_execute("SET LOCAL lock_timeout TO DEFAULT")
                .await?;
        }
        self.check_placement(&tx, &a.scope).await?;
        let register = self.settings.collector.enabled && post && path == "platform/workflows";
        // Refuse reads by stale processes even if this listener predates enrollment.
        if capture || path == "platform/workflows" || detail.is_some() || protected_registry_request
        {
            intake::check(self, &tx, &a.scope).await?;
        }
        self.check_governance(&tx, &a.scope).await?;
        if let Some(job) = claim
            && !jobs::live(&tx, &a.scope, job).await?
        {
            return Ok(rejected(
                "LEASE_LOST",
                "This attempt no longer owns its lease",
            ));
        }
        if !self.current(a, step_up).await {
            return Ok(authorization::revoked());
        }
        let parts: Vec<_> = path.split('/').collect();
        let workflow_scope = match parts.as_slice() {
            ["platform", "workflows"] if post => input["id"].as_str(),
            ["platform", "workflows", workflow, ..] => Some(*workflow),
            _ => None,
        };
        let check_reviewers = matches!(path, STAGE | MOVE | "approvals" | "workspace")
            || matches!(
                parts.as_slice(),
                [
                    "platform",
                    "workflows",
                    _,
                    "reviews" | "resolve" | "transitions"
                ]
            );
        let federated = a.identity.is_some();
        let review_workflow = workflow_scope.unwrap_or(grants::SLIDES);
        let erasure = matches!(
            parts.as_slice(),
            [
                "platform",
                "workflows",
                _,
                "erasure-plan" | "erase" | "subject-erasure-plan" | "subject-erase"
            ]
        ) && post;
        let erase = erasure && matches!(parts.last(), Some(&("erase" | "subject-erase")));
        let subject_request = erasure
            && matches!(
                parts.last(),
                Some(&("subject-erasure-plan" | "subject-erase"))
            );
        let mut subject = None;
        let mut subject_proof = None;
        if erasure && let Some(workflow) = workflow_scope {
            if !input.is_object()
                || input.get(subject_lineage::PROOF).is_some()
                || input.get("__team_lineage").is_some()
                || subject_request != input.get("subject").is_some()
            {
                return Ok((
                    StatusCode::UNPROCESSABLE_ENTITY,
                    json!({
                    "code":"INVALID_INPUT","message":"Supply an erasure object with subject only on subject withdrawal routes",
                    }),
                ));
            }
            if let Some(handle) = input.get("subject") {
                let Some(handle) = handle
                    .as_str()
                    .filter(|handle| subject_lineage::valid_subject(handle))
                else {
                    return Ok((
                        StatusCode::UNPROCESSABLE_ENTITY,
                        json!({
                            "code":"INVALID_INPUT","message":"Supply a canonical opaque subject UUID",
                        }),
                    ));
                };
                let Some(proof) = self.subject_proof(a, workflow, handle).await else {
                    return Ok(subject_lineage::denied());
                };
                subject = Some((workflow, handle));
                subject_proof = Some(proof);
            }
        }
        let tombstone_read =
            !post && matches!(parts.as_slice(), ["platform", "workflows", _, "tombstone"]);
        let emergency = post && matches!(parts.as_slice(), ["platform", "workflows", _, "revoke"]);
        let protected = if path.starts_with("platform/") {
            workflow_scope.filter(|_| !erasure && !tombstone_read && !emergency)
        } else {
            Some(grants::SLIDES)
        };
        if let Some(workflow) = protected
            && !self.source_permitted(&tx, a, workflow).await?
        {
            return Ok(grants::denied());
        }
        let retention_limits = if let Some(op) = retention_request {
            let Some(policy) = self
                .config
                .platform
                .revision_retention
                .as_ref()
                .filter(|policy| policy.workflows.contains(op.workflow))
            else {
                return Ok((
                    StatusCode::FORBIDDEN,
                    json!({
                        "code":"POLICY_DENIED","message":"Revision retention is not enabled for this workflow"
                    }),
                ));
            };
            if !a.can("eraser")
                || !a.can("payload")
                || !self.governance_enabled()
                || !self.current_catalog(op.workflow).await
            {
                return Ok((
                    StatusCode::FORBIDDEN,
                    json!({
                        "code":"POLICY_DENIED","message":"Current revision retention authority is required"
                    }),
                ));
            }
            if input.get("__team_retention").is_some() || retention::version(input).is_none() {
                return Ok((
                    StatusCode::UNPROCESSABLE_ENTITY,
                    json!({
                        "code":"INVALID_INPUT","message":"Supply a revision digest without reserved team metadata"
                    }),
                ));
            }
            Some(policy.max_scan_bytes)
        } else {
            None
        };
        if let Some(workflow) = workflow_scope
            && !tombstone_read
            && !erase
            && tx
                .query_opt(
                    "SELECT 1 FROM cp_platform_tombstones WHERE scope=$1 AND workflow=$2",
                    &[&a.scope, &workflow],
                )
                .await?
                .is_some()
        {
            return Ok(rejected(
                "WORKFLOW_ERASED",
                "This workflow was permanently erased",
            ));
        }
        let fingerprint = if let Some(proof) = &subject_proof {
            Sha256::digest(serde_json::to_vec(&json!([path, input, proof]))?).to_vec()
        } else if contract.is_some() {
            Sha256::digest(serde_json_canonicalizer::to_vec(&json!([
                "kit-v1", path, input
            ]))?)
            .to_vec()
        } else {
            Sha256::digest(serde_json::to_vec(&json!([path, input]))?).to_vec()
        };
        let purpose = json!(["receipt", a.actor, key]).to_string();
        let mut prior_pin = None;
        if post && let Some(row)=tx.query_opt("SELECT digest,response FROM cp_requests WHERE scope=$1 AND actor=$2 AND request_key=$3",&[&a.scope,&a.actor,&key]).await? {
            if row.get::<_,Vec<u8>>(0)!=fingerprint{return Ok(rejected("KEY_REUSED","Use a different idempotency key for changed input"))}
            if !self.current(a,step_up).await {return Ok(authorization::revoked());}
            let bytes=a.open(&purpose,row.get(1))?;
            let (status,body):(u16,Value)=serde_json::from_slice(&bytes)?;
            if path.starts_with("platform/") && path.ends_with("/resolve") {
                prior_pin=Some((StatusCode::from_u16(status)?,body));
            } else {
                if component_revision || binding_request || retention_request.is_some() {
                    let workflow = protected.context("Missing registry workflow scope")?;
                    if retention_request.is_some() && !self.current_catalog(workflow).await {
                        return Ok(authorization::revoked());
                    }
                    if !self.source_permitted(&tx, a, workflow).await? {
                        return Ok(grants::denied());
                    }
                    if !self.current(a, step_up).await {
                        return Ok(authorization::revoked());
                    }
                    if self.check_placement(&tx, &a.scope).await.is_err() {
                        return Ok(placement_expired());
                    }
                }
                return Ok((StatusCode::from_u16(status)?,body))
            }
        }
        if post
            && claim.is_none()
            && contract.is_none()
            && self.settings.queue.require_for_runs
            && matches!(
                parts.as_slice(),
                ["experiments"]
                    | [
                        "platform",
                        "workflows",
                        _,
                        "runs" | "experiments" | "optimize"
                    ]
            )
        {
            return Ok(rejected(
                "QUEUE_REQUIRED",
                "Submit this operation to the project job queue",
            ));
        }
        let available = if limited {
            let items = input["events"].as_array().map_or(0, Vec::len);
            if let Some(reply) =
                intake::reserve(self, &tx, &a.scope, i64::try_from(items)?, wire_bytes).await?
            {
                return Ok(reply);
            }
            let capacity = self.settings.collector.snapshot_bytes
                - collector::receipt_bytes(&tx, &a.scope).await?;
            // Do not hydrate an already oversized snapshot merely to decline intake.
            let size = match &object {
                Some(id) => {
                    disk::metadata(self.settings.objects.join(Uuid::parse_str(id)?.to_string()))
                        .await?
                        .len()
                }
                None => 0,
            };
            if capacity <= 0 || size >= capacity as u64 {
                return Ok(collector::storage_limit());
            }
            Some(capacity as usize)
        } else {
            None
        };
        let retention_inventory = if let Some(op) = retention_request {
            match retention::inspect(
                &tx,
                a,
                op.workflow,
                retention::version(input).expect("validated revision"),
                retention_limits.expect("validated retention limits"),
            )
            .await?
            {
                Ok(inventory) => Some(inventory),
                Err(refusal) => return Ok(refusal),
            }
        } else {
            None
        };
        let publication = snapshots::begin(self, &a.scope).await?;
        let mut cfg = self.config.clone();
        cfg.database = publication.scratch.join("state.sqlite3");
        let tombstoned = if component_impact {
            tx.query(
                "SELECT workflow FROM cp_platform_tombstones WHERE scope=$1",
                &[&a.scope],
            )
            .await?
            .into_iter()
            .map(|row| row.get::<_, String>(0))
            .collect::<std::collections::BTreeSet<_>>()
        } else {
            std::collections::BTreeSet::new()
        };
        if component_impact {
            cfg.platform
                .workflows
                .retain(|id, _| !tombstoned.contains(id));
        }
        if let Some(id) = &object {
            let file = self.settings.objects.join(Uuid::parse_str(id)?.to_string());
            let ciphertext = snapshot_buffer::read(file).await?;
            if !self.current(a, step_up).await {
                return Ok(authorization::revoked());
            }
            disk::write(&cfg.database, snapshot_buffer::open(a, id, ciphertext)?).await?;
        }
        let dbpath = cfg.database.clone();
        let prior_id = detail
            .filter(|_| self.settings.collector.enabled && object.is_some())
            .map(str::to_owned);
        let review_registration = workflow_scope
            .filter(|_| check_reviewers)
            .map(str::to_owned);
        let (service, prior_record, registered_review) = tokio::task::spawn_blocking(move || {
            let registered_config = review_registration
                .as_ref()
                .is_some_and(|id| cfg.platform.workflows.contains_key(id));
            let service = Service::open(cfg)?;
            let registered_review = match review_registration {
                Some(id) => registered_config || service.stored_workflow(&id)?.is_some(),
                None => false,
            };
            let prior = match prior_id {
                Some(id) => service.stored_workflow(&id)?,
                None => None,
            };
            Ok::<_, contextplay::Error>((service, prior, registered_review))
        })
        .await??;
        let (roster, review_epoch) =
            if registered_review || (check_reviewers && workflow_scope.is_none()) {
                let roster = self.reviewers(&a.scope, review_workflow).await;
                let epoch = self.review_epoch(&tx, a, review_workflow, &roster).await?;
                if roster.is_none() {
                    return Ok(authorization::revoked());
                }
                (roster, Some(epoch))
            } else {
                (None, None)
            };
        let service = match (&roster, &review_epoch) {
            (Some(members), Some(epoch)) => service
                .with_team_reviewers(members.clone(), federated)
                .with_review_epoch(epoch.clone()),
            _ => service,
        };
        if !self.current(a, step_up).await {
            return Ok(authorization::revoked());
        }
        // Registered provider admission always disables provider access in Team mode.
        let service = if let (Some(job), Some(workflow)) = (claim, study::workflow(path)) {
            service.with_study_journal(study::Journal::new(self, a, job, workflow))
        } else {
            service
        };
        let authority = if path.starts_with("platform/") {
            self.governance_roster(&a.scope, workflow_scope.unwrap_or_default())
                .await
        } else {
            None
        };
        let service = match &authority {
            Some(roster) => service.with_governance(roster.clone()),
            None => service,
        };
        // The proof belongs to the sealed worker payload, never to the public study.
        if let (
            Some(job),
            [
                "platform",
                "workflows",
                workflow,
                "experiments" | "optimize",
            ],
        ) = (claim, parts.as_slice())
            && let Err(error) = service.check_execution_binding(
                workflow,
                input,
                job.payload.get("binding_resolution"),
            )
        {
            return Ok(platform::failure(error));
        }
        let before = service.channel()?;
        let generation = before["generation"]
            .as_i64()
            .context("missing generation")?;
        if contract == Some(kit::Operation::Transition) {
            if input["expected_generation"] != generation {
                return Ok(kit::stale());
            }
            if input["action"] == "rollback"
                && let Err(e) = service.kit_rollback_evidence(
                    generation as u64,
                    input["revision"].as_str().context("missing revision")?,
                    input["evidence_id"].as_str().context("missing evidence")?,
                )
            {
                return Ok(kit::failure(e));
            }
        }
        let internal_key = format!("{:x}", Sha256::digest(&purpose));
        if let Some(receipt) = prior_pin {
            // Recheck revocation in the active encrypted project even on a replayed receipt.
            let (code, verified) = self
                .platform_operation(a, service, true, path, &internal_key, input, None)
                .await?;
            if !code.is_success() {
                return Ok((code, verified));
            }
            let expires = receipt.1["attestation"]["payload"]["expires_at"]
                .as_u64()
                .unwrap_or_default();
            if receipt.1["pin_id"] != verified["pin_id"]
                || expires <= SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs()
            {
                return Ok(rejected(
                    "STALE_PIN",
                    "Resolve a fresh release pin with a new request key",
                ));
            }
            if self
                .review_epoch_changed(&tx, a, review_workflow, &review_epoch)
                .await?
                || !self.current(a, step_up).await
                || (authority.is_some()
                    && authority
                        != self
                            .governance_roster(&a.scope, workflow_scope.unwrap_or_default())
                            .await)
            {
                return Ok(authorization::revoked());
            }
            if let Some(workflow) = protected
                && !self.source_permitted(&tx, a, workflow).await?
            {
                return Ok(grants::denied());
            }
            return Ok(receipt);
        }
        if path.starts_with("platform/")
            && post
            && (path.ends_with("/jobs") || claim.is_some())
            && self.config.worker_pin().is_some()
        {
            let check = service.clone();
            if tokio::task::spawn_blocking(move || check.check_worker())
                .await?
                .is_err()
            {
                return Ok(rejected(
                    "WORKER_UNTRUSTED",
                    "The queued worker must have a current review",
                ));
            }
        }
        // A kit worker must re-resolve the private plan. The sealed job has no legacy
        // executable input, so a stale worker cannot run it as an ordinary replay.
        let kit_job = claim.and_then(|job| job.payload.get("kit_v1"));
        let mut build = None;
        let execution;
        let input = if let Some(marker) = kit_job {
            if marker["principal"] != kit::principal(a) || !a.can("replay") || !a.can("payload") {
                return Ok(authorization::revoked());
            }
            let resolved = match kit::resolve(service.clone(), a, &marker["submit"]).await? {
                Ok(v) => v,
                Err(reply) => return Ok(reply),
            };
            build = resolved.build;
            execution = resolved.input;
            &execution
        } else {
            input
        };
        let service = service.with_kit_worker(build.clone());
        if let Some(job) = claim
            && !path.starts_with("platform/")
        {
            let (status, plan) = local(
                service.clone(),
                &self.config.project,
                true,
                "replays:plan",
                &format!("plan-{internal_key}"),
                input,
            )
            .await?;
            if !status.is_success()
                || job.payload["generation"] != generation
                || job.payload["plan"] != plan
            {
                return Ok(rejected(
                    "STALE_PLAN",
                    "Queue a new experiment against the current pin",
                ));
            }
        }
        let mut erasure_input = input.clone();
        if erasure && let Some(workflow) = workflow_scope {
            if let Some(proof) = &subject_proof {
                erasure_input[subject_lineage::PROOF] = proof.clone();
            }
            index_legacy_jobs(&tx, a, workflow).await?;
            let jobs = tx.query(
                "SELECT id,state,fence FROM cp_jobs WHERE scope=$1 AND platform_workflow=$2 ORDER BY id FOR UPDATE",
                &[&a.scope,&workflow],
            ).await?;
            erasure_input["__team_lineage"] = json!(
                jobs.iter()
                    .map(|row| json!([
                        row.get::<_, String>(0),
                        row.get::<_, String>(1),
                        row.get::<_, i64>(2)
                    ]))
                    .collect::<Vec<_>>()
            );
        }
        let retention_input = if let Some(inventory) = &retention_inventory {
            let Some(roster) = &authority else {
                return Ok((
                    StatusCode::FORBIDDEN,
                    json!({
                        "code":"POLICY_DENIED","message":"Current revision retention authority is required"
                    }),
                ));
            };
            let mut value = input.clone();
            value["__team_retention"] = inventory.envelope(&roster.policy_sha256);
            Some(value)
        } else {
            None
        };
        if !self.current(a, step_up).await {
            return Ok(authorization::revoked());
        }
        self.check_placement(&tx, &a.scope).await?;
        let impact_visibility = if component_impact {
            self.component_visibility(a, &tombstoned).await
        } else {
            None
        };
        let (code, mut result) = match (post, path) {
            (_, _)
                if matches!(
                    contract,
                    Some(kit::Operation::Preview | kit::Operation::Inputs)
                ) =>
            {
                kit::preview(service.clone(), a, contract.expect("preview"), input).await?
            }
            (true, "experiments") if contract == Some(kit::Operation::Submit) => {
                let resolved = match kit::resolve(service.clone(), a, input).await? {
                    Ok(v) => v,
                    Err(reply) => return Ok(reply),
                };
                build = resolved.build;
                kit::enqueue(self, &tx, a, input, &resolved.plan).await?
            }
            (false, PIN) if contract == Some(kit::Operation::Channel) => {
                (StatusCode::OK, kit::index(&before))
            }
            (true, p) if p.starts_with("platform/") && p.ends_with("/jobs") => {
                let operation = input["operation"].as_str().unwrap_or_default();
                let Some(request) = input["request"].as_object() else {
                    return Ok(rejected("INVALID_INPUT", "Supply a job request object"));
                };
                if !matches!(operation, "runs" | "experiments" | "optimize") {
                    return Ok(rejected(
                        "INVALID_INPUT",
                        "Only reviewed runs and matrix studies may be queued",
                    ));
                }
                if input.get("binding_resolution").is_some()
                    || input.get("binding").is_some()
                    || request.contains_key("binding_resolution")
                    || operation == "runs" && request.contains_key("binding")
                {
                    return Ok(rejected(
                        "INVALID_INPUT",
                        "Bindings belong on plans and studies, never on job envelopes or run commands",
                    ));
                }
                let prefix = p.strip_suffix("jobs").context("Invalid job path")?;
                let field = if operation == "runs" {
                    "plan"
                } else {
                    "baseline"
                };
                let resource = if operation == "runs" {
                    "plans"
                } else {
                    "versions"
                };
                let Some(reference) = request
                    .get(field)
                    .and_then(Value::as_str)
                    .filter(|v| !v.contains('/') && !v.is_empty())
                else {
                    return Ok(rejected(
                        "INVALID_INPUT",
                        "Provide an immutable plan or baseline version",
                    ));
                };
                let (status, check) = self
                    .platform_operation(
                        a,
                        service.clone(),
                        false,
                        &format!("{prefix}{resource}/{reference}"),
                        "",
                        &Value::Null,
                        None,
                    )
                    .await?;
                if !status.is_success() {
                    return Ok((status, check));
                }
                let batch = operation != "runs";
                let mut request = Value::Object(request.clone());
                let calls = if batch {
                    let cap = request
                        .as_object_mut()
                        .unwrap()
                        .entry("max_calls")
                        .or_insert(json!(self.config.worker.max_inferences));
                    cap.as_i64().unwrap_or(0)
                } else {
                    let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                    if check["expires_at"]
                        .as_u64()
                        .is_none_or(|expires| expires <= now)
                        || self
                            .config
                            .worker_pin()
                            .is_some_and(|(digest, _)| check["worker_digest"] != digest)
                        || check["plan_ttl_seconds"] != self.config.platform.plan_ttl_seconds
                        || ["expected_plan_digest", "digest"].iter().any(|field| {
                            request
                                .get(*field)
                                .is_some_and(|value| value != &check["plan_digest"])
                        })
                    {
                        return Ok(rejected(
                            "STALE_PLAN",
                            "Review a fresh plan before enqueueing",
                        ));
                    }
                    check["estimated_calls"]
                        .as_i64()
                        .context("Plan lacks its call allowance")?
                };
                let workflow = workflow_scope.context("Missing job workflow scope")?;
                let mut payload = json!({"path":format!("{prefix}{operation}"),"input":request});
                if batch {
                    match service.resolve_execution_binding(workflow, &request) {
                        Ok(Some(resolution)) => payload["binding_resolution"] = resolution,
                        Ok(None) => (),
                        Err(error) => return Ok(platform::failure(error)),
                    }
                } else {
                    if let Err(error) = service.check_plan_binding(workflow, &check) {
                        return Ok(platform::failure(error));
                    }
                    if let Some(pin) = check.get("binding_resolution") {
                        payload["binding_resolution"] = pin.clone();
                    }
                }
                self.enqueue(&tx, a, workflow_scope, payload, calls, batch)
                    .await?
            }
            (_, p) if p.starts_with("platform/") => {
                self.platform_operation(
                    a,
                    service.clone(),
                    post,
                    p,
                    &internal_key,
                    if erasure {
                        &erasure_input
                    } else {
                        retention_input.as_ref().unwrap_or(input)
                    },
                    impact_visibility.clone(),
                )
                .await?
            }
            (false, PIN) => (StatusCode::OK, self.manifest(a, "production", &before)?),
            (false, STAGE) => {
                let row = tx
                    .query_opt(
                        "SELECT s.generation,r.revision,r.score,r.reviewer,r.federated,r.evidence FROM cp_staging s
                    JOIN cp_reviews r ON r.scope=s.scope AND r.evidence=s.evidence
                    WHERE s.scope=$1 AND r.generation=$2 AND r.expires>clock_timestamp() AND r.reviewer IS NOT NULL AND r.review_epoch=$5
                    AND (NOT r.federated OR EXISTS(SELECT 1 FROM cp_revision_creators c
                            WHERE c.scope=r.scope AND c.revision=r.revision AND c.creator<>r.reviewer
                            AND r.reviewer<>ALL(c.drafters)))
                    AND r.score->>'policy'=$3 AND r.score->>'dataset_digest'=$4",
                        &[&a.scope,&generation,&service.current_policy(),&service.holdout_digest(),&review_epoch],
                    )
                    .await?;
                let Some(row) =
                    row.filter(|r| reviewer_allowed(&roster, r.get(3), r.get(4), federated))
                else {
                    return Ok((
                        StatusCode::NOT_FOUND,
                        json!({"code":"NOT_STAGED","message":"Approve a holdout to stage its revision"}),
                    ));
                };
                let revision: &str = row.get(1);
                let Some(bundle) =
                    service.review_bundle(row.get(5), revision, generation, &row.get(2))?
                else {
                    return Ok((
                        StatusCode::NOT_FOUND,
                        json!({"code":"NOT_STAGED","message":"No matching current evaluation"}),
                    ));
                };
                let stage =
                    json!({"generation":row.get::<_,i64>(0),"revision":revision,"bundle":bundle});
                (StatusCode::OK, self.manifest(a, "staging", &stage)?)
            }
            (true, "approvals") => {
                if !verified_review(&tx, a, &service, input, generation).await?
                    || !review(&tx, a, input, generation, true, &roster, &review_epoch).await?
                {
                    return Ok(rejected(
                        "INVALID_REVIEW",
                        "Require a passing, unexpired holdout from a different author at this generation",
                    ));
                }
                let evidence = input["evidence_id"].as_str().context("missing evidence")?;
                tx.execute("INSERT INTO cp_staging(scope,evidence,generation) VALUES($1,$2,1)
                    ON CONFLICT(scope) DO UPDATE SET evidence=excluded.evidence,generation=cp_staging.generation+1",
                    &[&a.scope,&evidence]).await?;
                (
                    StatusCode::OK,
                    json!({"approved":true,"evidence_id":input["evidence_id"],"reviewer":a.actor}),
                )
            }
            (true, "jobs") => {
                let (status, plan) = local(
                    service.clone(),
                    &self.config.project,
                    true,
                    "replays:plan",
                    &internal_key,
                    input,
                )
                .await?;
                if !status.is_success() {
                    return Ok((status, plan));
                }
                let calls = plan["inferences"]
                    .as_i64()
                    .context("Missing slide inference count")?;
                let payload = json!({"input":input,"plan":plan,"generation":generation});
                self.enqueue(&tx, a, Some(grants::SLIDES), payload, calls.max(1), false)
                    .await?
            }
            _ => {
                if post
                    && path == MOVE
                    && input["action"] != "rollback"
                    && (!verified_review(&tx, a, &service, input, generation).await?
                        || !review(&tx, a, input, generation, false, &roster, &review_epoch)
                            .await?)
                {
                    return Ok(rejected(
                        "APPROVAL_REQUIRED",
                        "Require an independent review of this exact revision and generation",
                    ));
                }
                local(
                    service.clone(),
                    &self.config.project,
                    post,
                    path,
                    &internal_key,
                    input,
                )
                .await?
            }
        };
        if protected_registry_request && !code.is_success() {
            if component_impact
                && impact_visibility != self.component_visibility(a, &tombstoned).await
            {
                return Ok(grants::denied());
            }
            if let Some(workflow) = protected
                && !self.source_permitted(&tx, a, workflow).await?
            {
                return Ok(grants::denied());
            }
            if !self.current(a, step_up).await {
                return Ok(authorization::revoked());
            }
            self.check_placement(&tx, &a.scope).await?;
        }
        let denied = if !code.is_success() {
            Some((code, result.clone()))
        } else if let Some(workflow) = protected
            && !self.source_permitted(&tx, a, workflow).await?
        {
            Some(grants::denied())
        } else {
            None
        };
        if let Some(failure) = denied {
            if limited {
                tx.rollback().await?;
                drop(publication);
                self.recover_snapshots(&mut db, std::slice::from_ref(&a.scope))
                    .await;
            }
            return Ok(failure);
        }
        if let Some(op) = retention_request.filter(|op| op.collect)
            && let Some(inventory) = &retention_inventory
            && !inventory.retire(&tx, a, op.workflow, &result).await?
        {
            tx.rollback().await?;
            drop(publication);
            self.recover_snapshots(&mut db, std::slice::from_ref(&a.scope))
                .await;
            return Ok((
                StatusCode::CONFLICT,
                json!({
                    "code":"REVISION_IN_USE","message":"Team receipt lineage changed during collection"
                }),
            ));
        }
        if let Some(workflow) = protected
            && !post
            && a.can("payload")
        {
            grants::record_read(&tx, a, workflow, grants::Read::Resource).await?;
        }
        if !post
            && matches!(parts.as_slice(), ["platform", "workflows", _, "incidents"])
            && let Some(roster) = &authority
            && roster
                .catalog
                .contains_key(workflow_scope.unwrap_or_default())
        {
            let has = |duty: &str| {
                roster
                    .duties
                    .get(duty)
                    .is_some_and(|actors| actors.contains(&a.actor))
            };
            let owns_binding = roster
                .owners
                .values()
                .any(|actors| actors.contains(&a.actor));
            result["governance"] = json!({
                "actor": a.actor,
                "reviewer": has("reviewer"),
                "publisher": has("publisher"),
                "on_call": has("on_call"),
                "emergency": has("emergency"),
                "signoff_duties": (["binding_owner", "data_owner", "security_reviewer", "service_owner"]
                    .into_iter().filter(|duty| has(duty) && (*duty != "binding_owner" || owns_binding)).collect::<Vec<_>>()),
            });
        }
        if !post
            && binding_request
            && path.ends_with("/bindings")
            && let Some(roster) = &authority
            && roster
                .catalog
                .contains_key(workflow_scope.unwrap_or_default())
        {
            result["permissions"] = governance::binding_permissions(roster, &a.actor);
        }
        if !post
            && path == "platform/workflows"
            && let Some(items) = result["items"].as_array_mut()
        {
            if let Some(policy) = self.grants().await {
                items.retain(|item| {
                    item["id"]
                        .as_str()
                        .is_some_and(|id| policy.permits(self, a, id))
                });
            }
            if a.can("payload") {
                for item in items {
                    grants::record_read(
                        &tx,
                        a,
                        item["id"].as_str().context("Missing catalog ID")?,
                        grants::Read::Catalog,
                    )
                    .await?;
                }
            }
        }
        if component_impact {
            let items = result["items"]
                .as_array_mut()
                .context("Missing component impact items")?;
            items.retain(|item| {
                item["id"].as_str().is_some_and(|id| {
                    !tombstoned.contains(id)
                        && impact_visibility
                            .as_ref()
                            .is_none_or(|visible| visible.contains(id))
                })
            });
            for item in items {
                grants::record_read(
                    &tx,
                    a,
                    item["id"].as_str().context("Missing impact workflow ID")?,
                    grants::Read::Catalog,
                )
                .await?;
            }
        }
        if erase && let Some(workflow) = workflow_scope {
            registry::remove(&tx, &a.scope, workflow).await?;
            tx.execute(
                "DELETE FROM cp_distribution_signals WHERE scope=$1 AND workflow=$2",
                &[&a.scope, &workflow],
            )
            .await?;
            let fingerprint = result["fingerprint"]
                .as_str()
                .context("Missing erasure inventory fingerprint")?;
            tx.execute(
                "DELETE FROM cp_jobs WHERE scope=$1 AND platform_workflow=$2",
                &[&a.scope, &workflow],
            )
            .await?;
            tx.execute(
                "DELETE FROM cp_requests WHERE scope=$1 AND platform_workflow=$2",
                &[&a.scope, &workflow],
            )
            .await?;
            tx.execute("INSERT INTO cp_platform_tombstones(scope,workflow,actor,fingerprint) VALUES($1,$2,$3,$4)",
                &[&a.scope,&workflow,&a.actor,&fingerprint]).await?;
        }
        if !post && path == "workspace" {
            result["team"] = json!({"tenant":a.tenant,"actor":a.actor,"roles":a.roles});
            let mut reviews = vec![];
            for row in tx.query("SELECT r.evidence,r.revision,r.author,r.reviewer,r.score,r.federated,c.creator,$3=ANY(c.drafters),r.review_epoch
              FROM cp_reviews r LEFT JOIN cp_revision_creators c ON c.scope=r.scope AND c.revision=r.revision
              WHERE r.scope=$1 AND r.generation=$2 AND r.expires>clock_timestamp() ORDER BY r.expires DESC",&[&a.scope,&generation,&a.actor]).await?{
                let mut score:Value=row.get(4);
                let Some(bundle)=service.review_bundle(row.get(0), row.get(1), generation, &score)? else {continue;};
                score["bundle"]=bundle;
                score["evidence_id"]=json!(row.get::<_,String>(0));
                score["revision"]=json!(row.get::<_,String>(1));
                score["author"]=json!(row.get::<_,String>(2));
                let creator=row.get::<_,Option<&str>>(6);
                let authorizes=roster.as_ref().is_some_and(|names|names.contains(&a.actor)) && (!federated || creator.is_some());
                let approval_current = row.get::<_,Option<String>>(8) == review_epoch && row.get::<_,Option<&str>>(3).is_some();
                score["can_approve"]=json!(authorizes && a.can("reviewer") && !approval_current
                    && creator!=Some(a.actor.as_str()) && row.get::<_,Option<bool>>(7)!=Some(true) && score["author"]!=a.actor);
                score["approved"]=json!(approval_current && row.get::<_,Option<String>>(3).is_some_and(|name|reviewer_allowed(&roster,&name,row.get(5),federated)));
                score["expected_generation"]=json!(generation);
                reviews.push(score)
            }
            result["pending_reviews"] = json!(reviews);
        }
        if post && path == "drafts" {
            let draft = result["id"].as_str().context("Missing draft")?;
            tx.execute(
                "INSERT INTO cp_draft_creators(scope,draft,creator,revision) VALUES($1,$2,$3,$4)",
                &[
                    &a.scope,
                    &draft,
                    &a.actor,
                    &result["revision"].as_str().context("Missing revision")?,
                ],
            )
            .await?;
        }
        if post && matches!(path, "versions" | "revisions") {
            let revision = result["revision"].as_str().context("Missing revision")?;
            if self.settings.federation.is_some()
                && let Some(draft) = result["draft_id"].as_str()
                && tx.query_opt(
                    "SELECT 1 FROM cp_draft_creators WHERE scope=$1 AND draft=$2 AND revision=$3",
                    &[&a.scope,&draft,&revision],
                ).await?.is_none()
            {
                return Ok(rejected(
                    "UNKNOWN_CREATOR",
                    "Save a fresh draft with current authorship before requesting review",
                ));
            }
            // Freeze all contributors to this exact content on the first save.
            // A clone or an evaluated bundle saved by digest has the same lineage.
            tx.execute(
                "INSERT INTO cp_revision_creators(scope,revision,creator,drafters)
                VALUES($1,$2,$3,ARRAY(SELECT DISTINCT creator FROM cp_draft_creators
                    WHERE scope=$1 AND revision=$2 ORDER BY creator)) ON CONFLICT DO NOTHING",
                &[&a.scope, &revision, &a.actor],
            )
            .await?;
        }
        if post && path == EVAL && valid_score(&result) && result["split"] == "holdout" {
            let score = json!({"policy":result["policy"],"dataset_digest":result["dataset_digest"],"passed":result["passed"],"cases":result["cases"],"dataset_id":result["dataset_id"]});
            let id = result["id"].as_str().context("missing evidence")?;
            let revision = result["revision"].as_str().context("missing revision")?;
            tx.execute("INSERT INTO cp_reviews(scope,evidence,revision,generation,author,score,expires) VALUES($1,$2,$3,$4,$5,$6,now()+$7::int*interval '1 second') ON CONFLICT DO NOTHING",
                &[&a.scope,&id,&revision,&generation,&a.actor,&score,&self.settings.review_seconds]).await?;
        }
        let channel = service.channel()?;
        if contract == Some(kit::Operation::Transition) {
            result = kit::index(&channel);
        }
        let deadline = service.governance_deadline();
        let check_worker = service.publication_guard();
        drop(service);
        let changed = object.is_none()
            || path == "platform/workflows"
            || (post
                && contract != Some(kit::Operation::Submit)
                && !matches!(path, "jobs" | "approvals" | "replays:plan"));
        let generation = channel["generation"]
            .as_i64()
            .context("missing generation")?;
        let revision = channel["revision"].as_str().context("missing revision")?;
        let receipt = if post {
            Some(a.seal(&purpose, &serde_json::to_vec(&(code.as_u16(), &result))?)?)
        } else {
            None
        };
        if changed {
            let id = &publication.id;
            let bytes = snapshot_buffer::seal_file(a, id, &dbpath).await?;
            if available.is_some_and(|limit| {
                bytes
                    .len()
                    .saturating_add(receipt.as_ref().map_or(0, Vec::len))
                    > limit
            }) {
                tx.rollback().await?;
                drop(publication);
                self.recover_snapshots(&mut db, std::slice::from_ref(&a.scope))
                    .await;
                return Ok(collector::storage_limit());
            }
            snapshots::write(self, &tx, &publication, &a.scope, object.as_deref(), bytes).await?;
            tx.execute(
                "UPDATE cp_projects SET object_id=$1,generation=$2,revision=$3 WHERE scope=$4",
                &[&id, &generation, &revision, &a.scope],
            )
            .await?;
        }
        // Only a committed registration can seed the read projection. A
        // detail GET may otherwise have discovered a catalog in scratch alone.
        if let Some(workflow) = workflow_scope
            && (register
                || (detail.is_some() && (changed || prior_record.as_ref() == Some(&result))))
        {
            registry::store(self, &tx, a, workflow, &result).await?;
        }
        if let Some(response) = receipt {
            // Unclassified legacy receipts are quarantined on tombstone replay.
            // Keep unrelated Slides history identifiable across a registry recovery.
            let source = if path.starts_with("platform/") {
                workflow_scope
            } else {
                Some(grants::SLIDES)
            };
            tx.execute("INSERT INTO cp_requests(scope,actor,request_key,digest,response,platform_workflow) VALUES($1,$2,$3,$4,$5,$6)",&[&a.scope,&a.actor,&key,&fingerprint,&response,&source]).await?;
            jobs::count_success(&tx, &a.scope, path, input, &result).await?;
            let state_change = path.ends_with("/revoke")
                || (path.ends_with("/telemetry") && result["stopped"] == true);
            let platform_transition =
                path.starts_with("platform/") && (path.ends_with("/transitions") || state_change);
            let audit_generation = if platform_transition {
                result["generation"].as_i64()
            } else {
                Some(generation)
            };
            let audit_revision = if state_change {
                result["state"]["version"].as_str()
            } else if platform_transition {
                result["version"].as_str()
            } else {
                Some(revision)
            };
            let mut notice = invalidations::notice(path, &result);
            if let Some(notice) = notice.as_mut()
                && self.settings.objectives.enabled
                && notice["kind"] == "transitions"
                && matches!(
                    input["action"].as_str(),
                    Some("stage" | "canary" | "promote")
                )
            {
                let policy = &self.settings.objectives.distribution;
                notice["distribution"] = json!(true);
                notice["distribution_ack_seconds"] = json!(policy.ack_seconds);
                notice["distribution_health_seconds"] = json!(policy.health_seconds);
            }
            // The release observation clock starts at the transactional outbox write.
            // All mandatory authorization and deadline checks still follow this write.
            tx.execute("INSERT INTO cp_outbox(scope,actor,event,generation,revision,notice,created) VALUES($1,$2,$3,$4,$5,$6,clock_timestamp())",&[&a.scope,&a.actor,&path,&audit_generation,&audit_revision,&notice]).await?;
        }
        let worker_refused = match check_worker {
            Some(check) => tokio::task::spawn_blocking(check).await?.is_err(),
            None => false,
        };
        let drifted = if let Some(expected) = build {
            let config = self.config.clone();
            tokio::task::spawn_blocking(move || config.kit_check_build(&expected))
                .await?
                .is_err()
        } else {
            false
        };
        let lost_lease = if let Some(job) = claim {
            let bytes = a.seal(&format!("result:{}", job.id), &serde_json::to_vec(&result)?)?;
            let finished = jobs::finish(self, &tx, &a.scope, job, "complete", &bytes).await?;
            let measured = if !path.starts_with("platform/") {
                result["candidate"]["counts"]["model"]
                    .as_i64()
                    .and_then(|candidate| {
                        candidate.checked_add(
                            result["baseline"]["counts"]["model"].as_i64().unwrap_or(0),
                        )
                    })
            } else if result["call_count_complete"] == true {
                result["actual_calls"].as_i64()
            } else {
                None
            };
            if finished && let Some(actual) = measured {
                tx.execute(
                    "UPDATE cp_queue_charges SET actual=$1 WHERE id=$2 AND scope=$3",
                    &[&actual, &job.charge, &a.scope],
                )
                .await?;
            }
            !finished
        } else {
            false
        };
        let require_staging = (!post && path == STAGE)
            || (post && (path == "approvals" || (path == MOVE && input["action"] != "rollback")));
        // Keep the final live checks after the last SQL mutation. A delayed
        // grant read must not make an old admission spendable before commit.
        let refreshed = std::time::Instant::now();
        if limited {
            intake::refresh(self, &tx, &a.scope).await?;
        }
        let registry_write =
            workflow_scope.filter(|_| post && (binding_request || retention_request.is_some()));
        let reviewer_changed = self
            .review_epoch_changed(&tx, a, review_workflow, &review_epoch)
            .await?;
        let refusal = if drifted {
            Some(rejected(
                "STALE_PLAN",
                "Worker build changed before publication",
            ))
        } else if worker_refused {
            Some(rejected(
                "WORKER_UNTRUSTED",
                "Worker admission changed before publication",
            ))
        } else if reviewer_changed || !self.current(a, step_up).await
            || (authority.is_some()
                && authority
                    != self
                        .governance_roster(&a.scope, workflow_scope.unwrap_or_default())
                        .await)
        {
            Some(authorization::revoked())
        } else if lost_lease {
            Some(rejected(
                "LEASE_LOST",
                "This attempt no longer owns its lease",
            ))
        } else if let Some(workflow) = protected
            && !self.source_permitted(&tx, a, workflow).await?
        {
            Some(grants::denied())
        } else if component_impact
            && impact_visibility != self.component_visibility(a, &tombstoned).await
        {
            Some(grants::denied())
        } else if let Some(reply) = self.publication_authority(
            &tx, a, protected_registry_request, step_up, registry_write, authority.as_ref(),
        ).await {
            Some(reply)
        } else if require_staging && tx.query_opt(
            "SELECT 1 FROM cp_staging s JOIN cp_reviews r ON r.scope=s.scope AND r.evidence=s.evidence
             WHERE s.scope=$1 AND ($2::text IS NULL OR s.evidence=$2) AND r.expires>clock_timestamp()",
            &[&a.scope,&input["evidence_id"].as_str()]).await?.is_none() {
            Some(rejected("INVALID_REVIEW","Staging approval expired before commit"))
        } else if limited && refreshed.elapsed() >= std::time::Duration::from_secs(1) {
            Some(collector::busy())
        } else if let Some((workflow, handle)) = subject
            && self.subject_proof(a, workflow, handle).await != subject_proof
        {
            Some(subject_lineage::denied())
        // Approval expiry must follow the last asynchronous permission read.
        } else if deadline <= SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() {
            if contract.is_some() || kit_job.is_some() || subject.is_some() {
                Some(rejected("STALE_PLAN", "Plan expired before commit"))
            } else {
                Some(rejected(
                    "POLICY_DENIED",
                    "The release authority expired before commit",
                ))
            }
        } else {
            None
        };
        if let Some(reply) = refusal {
            tx.rollback().await?;
            drop(publication);
            self.recover_snapshots(&mut db, std::slice::from_ref(&a.scope))
                .await;
            return Ok(reply);
        }
        tx.commit().await?;
        if post && code.is_success() {
            self.reporter
                .committed(&a.scope, path, &result, started.elapsed());
        }
        drop(publication);
        self.recover_snapshots(&mut db, std::slice::from_ref(&a.scope))
            .await;
        Ok((code, result))
    }
}

/// Authenticate legacy encrypted requests before assigning them to an erasure inventory.
async fn index_legacy_jobs(tx: &Transaction<'_>, access: &Access, workflow: &str) -> Result<()> {
    let rows = tx.query("SELECT id,request FROM cp_jobs WHERE scope=$1 AND platform_workflow IS NULL FOR UPDATE",&[&access.scope]).await?;
    for row in rows {
        let id: String = row.get(0);
        let payload: Value =
            serde_json::from_slice(&access.open(&format!("job:{id}"), row.get(1))?)?;
        if let Some(path) = payload["path"].as_str()
            && let ["platform", "workflows", id_workflow, _] =
                path.split('/').collect::<Vec<_>>().as_slice()
            && *id_workflow == workflow
        {
            tx.execute(
                "UPDATE cp_jobs SET platform_workflow=$1 WHERE scope=$2 AND id=$3",
                &[&workflow, &access.scope, &id],
            )
            .await?;
        }
    }
    Ok(())
}

fn reviewer_allowed(
    roster: &Option<std::collections::BTreeSet<String>>,
    actor: &str,
    signed_federated: bool,
    federated: bool,
) -> bool {
    signed_federated == federated && roster.as_ref().is_some_and(|names| names.contains(actor))
}

async fn verified_review(
    tx: &Transaction<'_>,
    a: &Access,
    service: &Service,
    input: &Value,
    generation: i64,
) -> Result<bool> {
    let (Some(evidence), Some(revision)) =
        (input["evidence_id"].as_str(), input["revision"].as_str())
    else {
        return Ok(false);
    };
    let Some(row) = tx.query_opt(
        "SELECT score FROM cp_reviews WHERE scope=$1 AND evidence=$2 AND revision=$3 AND generation=$4 FOR UPDATE",
        &[&a.scope,&evidence,&revision,&generation],
    ).await? else {
        return Ok(false);
    };
    Ok(service
        .review_bundle(evidence, revision, generation, &row.get(0))?
        .is_some())
}

async fn review(
    tx: &Transaction<'_>,
    a: &Access,
    v: &Value,
    g: i64,
    approve: bool,
    roster: &Option<std::collections::BTreeSet<String>>,
    epoch: &Option<String>,
) -> Result<bool> {
    let (Some(id), Some(rev), Some(generation)) = (
        v["evidence_id"].as_str(),
        v["revision"].as_str(),
        v["expected_generation"].as_i64(),
    ) else {
        return Ok(false);
    };
    if generation != g {
        return Ok(false);
    }
    let federated = a.identity.is_some();
    if approve {
        return Ok(tx.execute("UPDATE cp_reviews SET reviewer=$5,federated=$6,review_epoch=$7 WHERE scope=$1 AND evidence=$2 AND revision=$3 AND generation=$4 AND expires>clock_timestamp() AND author<>$5 AND (reviewer IS NULL OR review_epoch IS DISTINCT FROM $7)
                 AND (NOT $6 OR EXISTS(SELECT 1 FROM cp_revision_creators WHERE scope=$1 AND revision=$3))
                 AND NOT EXISTS(SELECT 1 FROM cp_revision_creators WHERE scope=$1 AND revision=$3 AND (creator=$5 OR $5=ANY(drafters)))",
            &[&a.scope,&id,&rev,&g,&a.actor,&federated,epoch]).await?==1);
    }
    Ok(tx.query_opt("SELECT reviewer,federated FROM cp_reviews WHERE scope=$1 AND evidence=$2 AND revision=$3 AND generation=$4 AND expires>clock_timestamp() AND reviewer IS NOT NULL AND reviewer<>author AND review_epoch=$5
       AND (NOT federated OR EXISTS(SELECT 1 FROM cp_revision_creators c WHERE c.scope=$1 AND c.revision=$3 AND c.creator<>cp_reviews.reviewer AND cp_reviews.reviewer<>ALL(c.drafters)))
       AND EXISTS(SELECT 1 FROM cp_staging WHERE scope=$1 AND evidence=$2)",&[&a.scope,&id,&rev,&g,epoch]).await?.is_some_and(|r|reviewer_allowed(roster,r.get(0),r.get(1),federated)))
}
