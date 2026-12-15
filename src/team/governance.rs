//! Operator-owned authorities for registered releases.
use super::*;
use contextplay::GovernanceRoster;
use std::collections::{BTreeMap, BTreeSet};

pub(super) const DUTIES: [&str; 9] = [
    "editor",
    "reviewer",
    "publisher",
    "binding_owner",
    "data_owner",
    "security_reviewer",
    "service_owner",
    "on_call",
    "replay",
];

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Policy {
    pub(super) enabled: bool,
    binding_archives: bool,
    followup_seconds: u64,
    exception_seconds: u64,
    epoch: i64,
    replaces: BTreeMap<String, String>,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            enabled: false,
            binding_archives: false,
            followup_seconds: 86400,
            exception_seconds: 0,
            epoch: 1,
            replaces: BTreeMap::new(),
        }
    }
}

impl Policy {
    pub(super) fn validate(&self, config: &Config) -> Result<()> {
        ensure!(
            (1..=604800).contains(&self.followup_seconds),
            "Governance followup_seconds must be between 1 and 604800"
        );
        ensure!(
            self.exception_seconds <= 86400 && (self.enabled || self.exception_seconds == 0),
            "Governance exception_seconds must be between 0 and 86400 and requires governance"
        );
        ensure!(
            (1..=9_007_199_254_740_991).contains(&self.epoch)
                && (self.enabled || (self.epoch == 1 && self.replaces.is_empty()))
                && self.replaces.values().all(|digest| {
                    digest.len() == 64
                        && digest
                            .bytes()
                            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                }),
            "Invalid governance epoch or replacement digest"
        );
        ensure!(
            config.platform.revision_retention.is_none() || self.enabled,
            "Team revision retention requires governance"
        );
        ensure!(
            !self.binding_archives || self.enabled,
            "Binding archives require governance"
        );
        ensure!(
            !self.enabled || config.platform.rollout.enabled,
            "Team governance requires platform.rollout.enabled"
        );
        Ok(())
    }
}

/// Return only the caller's effective duties, scoped to the requested workflow.
pub(super) fn binding_permissions(roster: &GovernanceRoster, actor: &str) -> Value {
    let has = |role: &str| {
        roster
            .duties
            .get(role)
            .is_some_and(|actors| actors.contains(actor))
    };
    let owns = roster
        .owners
        .iter()
        .filter(|(_, actors)| actors.contains(actor))
        .map(|(name, _)| name)
        .collect::<Vec<_>>();
    let mut permissions =
        json!({"actor":actor,"propose":has("editor"),"review":has("reviewer"),"owns":owns});
    if has("binding_archive") {
        permissions["archive"] = json!(true);
    }
    permissions
}

fn binding(path: &str) -> Option<(&str, &str)> {
    let (workflow, rest) = path.split_once('/')?;
    let (agent, call) = rest.split_once('/')?;
    [workflow, agent, call]
        .into_iter()
        .all(|id| {
            (1..=100).contains(&id.len())
                && !matches!(id, "." | "..")
                && id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        })
        .then_some((workflow, rest))
}

pub(super) fn validate_ownership(member: &Member) -> Result<()> {
    ensure!(
        member.owns_bindings.is_empty() || member.roles.iter().any(|role| role == "binding_owner"),
        "owns_bindings requires the binding_owner role"
    );
    let mut unique = BTreeSet::new();
    ensure!(
        member
            .owns_bindings
            .iter()
            .all(|path| binding(path).is_some() && unique.insert(path)),
        "owns_bindings must list unique workflow/agent/call paths"
    );
    Ok(())
}

impl Access {
    /// Check the locally assigned role and its prerequisites.
    pub(super) fn governance_duty(&self, duty: &str) -> bool {
        self.can(duty)
            && match duty {
                "publisher" => true,
                "on_call" => self.can("publisher"),
                _ => self.can("payload"),
            }
    }
}

pub(super) struct RosterInputs {
    humans: Option<BTreeSet<String>>,
    grants: Option<grants::Grants>,
}

impl RosterInputs {
    /// Recheck temporary grants even for callers outside the release duty roster.
    pub(super) fn permits(&self, team: &Team, actor: &Access, workflow: &str) -> bool {
        self.grants
            .as_ref()
            .is_none_or(|g| g.permits(team, actor, workflow))
    }
}

impl Team {
    pub(super) fn governance_enabled(&self) -> bool {
        self.settings.governance.enabled
    }

    /// Absent only when disabled, since absent authorization inputs must never enable legacy behavior.
    pub(super) async fn governance_roster(
        &self,
        scope: &str,
        workflow: &str,
    ) -> Option<GovernanceRoster> {
        if !self.governance_enabled() {
            return None;
        }
        let inputs = self.roster_inputs(scope).await;
        Some(self.effective_roster(scope, workflow, &inputs))
    }

    /// Keep source grants available for synchronous expiry checks after database waits.
    pub(super) async fn roster_inputs(&self, scope: &str) -> RosterInputs {
        let grants = self.grants().await;
        let humans = if let Some(federation) = &self.settings.federation {
            Some(
                self.settings
                    .collector
                    .authority(federation.governance_humans(&self.members, scope))
                    .await
                    .unwrap_or_default(),
            )
        } else {
            None
        };
        RosterInputs { humans, grants }
    }

    pub(super) fn effective_roster(
        &self,
        scope: &str,
        workflow: &str,
        inputs: &RosterInputs,
    ) -> GovernanceRoster {
        let RosterInputs { humans, grants } = inputs;
        let mut roster = GovernanceRoster {
            duties: BTreeMap::new(),
            owners: BTreeMap::new(),
            followup_seconds: self.settings.governance.followup_seconds,
            exception_seconds: self.settings.governance.exception_seconds,
            epoch: self.settings.governance.epoch as u64,
            catalog: self.catalog_pins.clone(),
            policy_sha256: self.governance_pins[scope]
                .clone()
                .expect("bound governance scope"),
        };
        for member in self.members.iter().filter(|member| {
            member.scope == scope
                && humans
                    .as_ref()
                    .is_none_or(|names| names.contains(&member.actor))
        }) {
            let permitted = grants
                .as_ref()
                .is_none_or(|policy| policy.permits(self, member, workflow));
            add_to_roster(&mut roster, member, workflow, permitted);
        }
        // Archive is a capability of the current policy, not a client-assigned role.
        if self.settings.governance.binding_archives
            && let Some(editors) = roster.duties.get("editor").cloned()
        {
            roster.duties.insert("binding_archive".into(), editors);
        }
        roster
    }

    /// Recheck the bound workflow after any wait on publication or placement.
    pub(super) async fn current_catalog(&self, workflow: &str) -> bool {
        let (Some(path), Some(pin)) = (
            self.config.platform.workflows.get(workflow),
            self.catalog_pins.get(workflow),
        ) else {
            return false;
        };
        tokio::fs::metadata(path).await.is_ok_and(|m| m.is_file())
            && tokio::fs::read(path)
                .await
                .is_ok_and(|bytes| format!("{:x}", Sha256::digest(bytes)) == *pin)
    }

    /// Check again inside the scope row lock, serializing release decisions with policy installation.
    pub(super) async fn check_governance(&self, tx: &Transaction<'_>, scope: &str) -> Result<()> {
        let expected = self
            .governance_pins
            .get(scope)
            .context("Unknown governance scope")?;
        let current = saved_policy(tx, scope, &self.config.project).await?;
        ensure!(
            current.as_ref().map(|(_, digest, _, _)| digest) == expected.as_ref()
                && current.as_ref().is_none_or(|(_, _, pinned, gc)| *pinned
                    == self.settings.governance.binding_archives
                    && *gc == self.config.platform.revision_retention.is_some()),
            "Team governance binding changed"
        );
        Ok(())
    }

    pub(super) async fn check_governance_connection(
        &self,
        db: &impl tokio_postgres::GenericClient,
    ) -> Result<()> {
        let scopes: Vec<_> = self.governance_pins.keys().collect();
        let rows = db
            .query(
                "SELECT scope, policy_sha256, archive_policy_sha256 IS NOT NULL, retention_policy_sha256 IS NOT NULL FROM cp_governance_scopes WHERE project=$1 AND scope=ANY($2)",
                &[&self.config.project, &scopes],
            )
            .await?;
        ensure!(
            rows.len() == usize::from(self.governance_enabled()) * scopes.len()
                && rows.iter().all(|row| {
                    let scope: &str = row.get(0);
                    let digest: &str = row.get(1);
                    row.get::<_, bool>(2) == self.settings.governance.binding_archives
                        && row.get::<_, bool>(3)
                            == self.config.platform.revision_retention.is_some()
                        && self.governance_pins.get(scope).and_then(Option::as_deref)
                            == Some(digest)
                }),
            "Team governance binding changed"
        );
        Ok(())
    }
}

fn add_to_roster(roster: &mut GovernanceRoster, member: &Access, workflow: &str, permitted: bool) {
    if member.governance_duty("on_call") {
        roster
            .duties
            .entry("emergency".into())
            .or_default()
            .insert(member.actor.clone());
    }
    if !permitted {
        return;
    }
    for duty in DUTIES {
        if member.governance_duty(duty) {
            roster
                .duties
                .entry(duty.into())
                .or_default()
                .insert(member.actor.clone());
        }
    }
    if member.governance_duty("binding_owner") {
        for (owner_workflow, call) in member.owns_bindings.iter().filter_map(|path| binding(path)) {
            if owner_workflow == workflow {
                roster
                    .owners
                    .entry(call.into())
                    .or_default()
                    .insert(member.actor.clone());
            }
        }
    }
}

async fn saved_policy(
    db: &impl tokio_postgres::GenericClient,
    scope: &str,
    project: &str,
) -> Result<Option<(i64, String, bool, bool)>> {
    Ok(db
        .query_opt(
            "SELECT epoch, policy_sha256, archive_policy_sha256 IS NOT NULL, retention_policy_sha256 IS NOT NULL FROM cp_governance_scopes WHERE scope=$1 AND project=$2",
            &[&scope, &project],
        )
        .await?
        .map(|row| (row.get(0), row.get(1), row.get(2),row.get(3))))
}

/// Identify an operator's mount without storing the raw path in PostgreSQL.
pub(super) fn path_digest(path: &Path) -> Result<String> {
    let absolute = std::path::absolute(path)?;
    let normalized = absolute.canonicalize().unwrap_or_else(|_| {
        let mut path = PathBuf::new();
        for part in absolute.components() {
            if part == std::path::Component::ParentDir {
                path.pop();
            } else {
                path.push(part.as_os_str());
            }
        }
        path
    });
    Ok(format!(
        "{:x}",
        Sha256::digest(normalized.as_os_str().as_encoded_bytes())
    ))
}

pub(super) struct Bindings {
    pub governance_pins: BTreeMap<String, Option<String>>,
    pub catalog_pins: Arc<BTreeMap<String, String>>,
}

async fn evidence_policy(
    settings: &Settings,
    config: &Config,
    catalog: &mut BTreeMap<String, String>,
) -> Result<Value> {
    let mut workflows = BTreeMap::new();
    for (id, path) in &config.platform.workflows {
        let metadata = tokio::fs::metadata(path)
            .await
            .context("Read governance catalog manifest")?;
        ensure!(
            metadata.is_file(),
            "Governance catalog manifests must be regular files"
        );
        let bytes = tokio::fs::read(path)
            .await
            .context("Read governance catalog manifest")?;
        let digest = format!("{:x}", Sha256::digest(bytes));
        workflows.insert(id, json!([path_digest(path)?, digest]));
        catalog.insert(id.clone(), digest);
    }
    let worker = &config.worker;
    let admission = if let Some(policy) = &worker.admission {
        Some(json!({
            "site_packages": path_digest(&policy.site_packages)?,
            "lockfile": path_digest(&policy.lockfile)?,
            "review": path_digest(&policy.review)?,
            "review_key_env": policy.review_key_env,
            "revocations": path_digest(&policy.revocations)?,
            "worker_pin": config.worker_pin(),
        }))
    } else {
        None
    };
    let mut evidence = json!({
        "rollout": config.platform.rollout,
        "evaluation": config.platform.evaluation,
        "review_seconds": config.platform.review_seconds,
        "source_grants": settings.source_grants.as_deref().map(path_digest).transpose()?,
        "federation": settings.federation.as_ref().map(identity::Federation::governance_authority).transpose()?,
        "workflows": workflows,
        "worker": {
            "executable": path_digest(&worker.executable)?,
            "pythonpath": path_digest(&worker.pythonpath)?,
            "attestation": worker.attestation.as_deref().map(path_digest).transpose()?,
            "verify_key_env": worker.verify_key_env,
            "admission": admission,
        },
    });
    if let Some(policy) = &config.platform.revision_retention {
        evidence["revision_retention_v1"] = json!(policy);
    }
    Ok(evidence)
}

/// Bind the effective assignment and evidence policy without retaining credentials or paths.
pub(super) async fn bind(
    tx: &Transaction<'_>,
    settings: &Settings,
    config: &Config,
    members: &[Access],
) -> Result<Bindings> {
    let mut grouped = BTreeMap::<_, Vec<_>>::new();
    for member in members {
        grouped.entry(&member.scope).or_default().push(member);
    }
    let policy = &settings.governance;
    let mut catalog = BTreeMap::new();
    let evidence = if policy.enabled {
        Some(evidence_policy(settings, config, &mut catalog).await?)
    } else {
        None
    };
    ensure!(
        policy
            .replaces
            .keys()
            .all(|tenant| members.iter().any(|m| m.tenant == *tenant)),
        "Governance replacement references an unknown tenant"
    );
    let mut pins = BTreeMap::new();
    for (scope, group) in grouped {
        let tenant = &group[0].tenant;
        let current = saved_policy(tx, scope, &config.project).await?;
        let expected = if let Some(evidence) = &evidence {
            let assignments: BTreeMap<_, _> = group
                .into_iter()
                .map(|member| {
                    let roles = member.roles.iter().collect::<BTreeSet<_>>();
                    let bindings = member.owns_bindings.iter().collect::<BTreeSet<_>>();
                    (&member.actor, json!([roles, bindings, member.identity]))
                })
                .collect();
            let document = json!([
                if policy.binding_archives {
                    "contextplay.team.governance.binding-archives.v1"
                } else {
                    "contextplay.team.governance.v1"
                },
                scope,
                policy.epoch,
                policy.followup_seconds,
                policy.exception_seconds,
                settings.region,
                evidence,
                assignments
            ]);
            Some(format!(
                "{:x}",
                Sha256::digest(serde_json_canonicalizer::to_vec(&document)?)
            ))
        } else {
            None
        };
        if expected.is_some()
            && current.as_ref().map(|(_, digest, _, _)| digest) != expected.as_ref()
        {
            // Serialize enrollment and rotation with worker claims, including first enrollment.
            tx.query_one(
                "SELECT project FROM cp_queue_schedule WHERE project=$1 FOR UPDATE",
                &[&config.project],
            )
            .await?;
            // Startup already holds the schema lock. Only a policy write needs to
            // wait for operations admitted under the prior scope binding.
            tx.query_one(
                "SELECT scope FROM cp_projects WHERE scope=$1 FOR UPDATE",
                &[&scope],
            )
            .await?;
        }
        if let Some(next) = &expected {
            let archive_pin = policy.binding_archives.then_some(next);
            let retention_pin = config.platform.revision_retention.as_ref().map(|_| next);
            if let Some((epoch, previous, archive_enabled, retention_enabled)) = &current {
                ensure!(
                    !retention_enabled || retention_pin.is_some(),
                    "Cannot remove revision retention enrollment. Pause with an empty workflow list"
                );
                ensure!(
                    previous != next || *retention_enabled == retention_pin.is_some(),
                    "Revision retention policy differs from enrollment"
                );
                ensure!(
                    !archive_enabled || policy.binding_archives,
                    "Governance cannot disable binding archives after enrollment"
                );
                ensure!(
                    previous != next || *archive_enabled == policy.binding_archives,
                    "Governance archive policy differs from enrollment"
                );
                if previous != next {
                    ensure!(
                        policy.epoch > *epoch && policy.replaces.get(tenant) == Some(previous),
                        "Governance binding changed without a trusted replacement"
                    );
                    let updated = tx.execute(
                        "UPDATE cp_governance_scopes SET epoch=$2, policy_sha256=$3, archive_policy_sha256=$4, retention_policy_sha256=$5
                         WHERE scope=$1 AND (archive_policy_sha256 IS NULL OR $4::text IS NOT NULL)
                           AND (retention_policy_sha256 IS NULL OR $5::text IS NOT NULL)",
                        &[&scope, &policy.epoch, next, &archive_pin, &retention_pin],
                    ).await?;
                    ensure!(
                        updated == 1,
                        "Governance cannot disable binding archives after enrollment"
                    );
                    record_epoch(tx, scope, policy.epoch, Some(previous), next).await?;
                }
            } else {
                ensure!(
                    !policy.replaces.contains_key(tenant),
                    "Governance replacement requires a current database binding"
                );
                tx.execute(
                    "INSERT INTO cp_governance_scopes(scope,project,epoch,policy_sha256,archive_policy_sha256,retention_policy_sha256) VALUES ($1,$2,$3,$4,$5,$6)",
                    &[&scope, &config.project, &policy.epoch, next, &archive_pin, &retention_pin],
                )
                .await?;
                record_epoch(tx, scope, policy.epoch, None, next).await?;
            }
        } else {
            ensure!(
                current.is_none(),
                "Governed scopes cannot reopen with governance disabled"
            );
        }
        pins.insert(scope.clone(), expected);
    }
    Ok(Bindings {
        governance_pins: pins,
        catalog_pins: Arc::new(catalog),
    })
}

async fn record_epoch(
    tx: &Transaction<'_>,
    scope: &str,
    epoch: i64,
    previous: Option<&String>,
    next: &str,
) -> Result<()> {
    tx.execute(
        "INSERT INTO cp_governance_history(scope,epoch,previous_sha256,policy_sha256) VALUES ($1,$2,$3,$4)",
        &[&scope, &epoch, &previous, &next],
    )
    .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes_gcm::KeyInit;

    #[test]
    fn ownership_requires_unique_exact_registered_bindings() {
        let mut member = Member {
            actor: "reviewer".into(),
            token_env: None,
            identity: None,
            roles: vec!["reviewer".into()],
            owns_bindings: vec!["example/analysis/call".into()],
        };
        assert!(validate_ownership(&member).is_err());
        member.roles.push("binding_owner".into());
        assert!(validate_ownership(&member).is_ok());
        member.owns_bindings.push("example/analysis/call".into());
        assert!(validate_ownership(&member).is_err());

        for path in [
            "example",
            "example/analysis",
            "/analysis/call",
            "example/../call",
            "example/analysis/",
            "example/analysis/call/extra",
            "example/analysis/*",
            "example/analysis/call ",
            "@slides/analysis/call",
        ] {
            assert!(binding(path).is_none(), "{path}");
        }
        assert_eq!(
            binding("example/a-b/c_1.v2"),
            Some(("example", "a-b/c_1.v2"))
        );
    }

    #[test]
    fn scoped_roster_checks_roles_payload_and_source_access() {
        let mut member = Access {
            tenant: "tenant".into(),
            scope: "scope".into(),
            actor: "reviewer".into(),
            roles: [
                "editor",
                "reviewer",
                "publisher",
                "binding_owner",
                "on_call",
            ]
            .into_iter()
            .map(String::from)
            .collect(),
            owns_bindings: vec![
                "example/analysis/call".into(),
                "other/analysis/call2".into(),
            ],
            token: Some([1; 32]),
            identity: None,
            session: None,
            cipher: Aes256Gcm::new_from_slice(&[2; 32]).unwrap(),
        };
        let empty = || GovernanceRoster {
            duties: BTreeMap::new(),
            owners: BTreeMap::new(),
            followup_seconds: 86400,
            exception_seconds: 0,
            epoch: 1,
            policy_sha256: "policy".into(),
            catalog: Arc::default(),
        };
        let mut roster = empty();
        add_to_roster(&mut roster, &member, "example", false);
        assert_eq!(roster.duties.keys().collect::<Vec<_>>(), vec!["emergency"]);
        assert!(roster.owners.is_empty());
        let mut roster = empty();
        add_to_roster(&mut roster, &member, "example", true);
        assert!(roster.duties["publisher"].contains("reviewer"));
        assert!(roster.duties["on_call"].contains("reviewer"));
        assert!(!roster.duties.contains_key("reviewer"));
        assert!(roster.owners.is_empty());
        member.roles.push("payload".into());
        add_to_roster(&mut roster, &member, "example", true);
        assert!(roster.duties["editor"].contains("reviewer"));
        assert!(roster.duties["reviewer"].contains("reviewer"));
        assert_eq!(
            roster.owners.keys().collect::<Vec<_>>(),
            vec!["analysis/call"]
        );
    }

    #[test]
    fn governance_settings_are_opt_in_and_strict() {
        let config: Config = serde_yaml::from_str(include_str!("../../config.yaml")).unwrap();
        assert!(!Policy::default().enabled);
        assert!(!Policy::default().binding_archives);
        assert_eq!(Policy::default().exception_seconds, 0);
        for input in [
            "enabled: true\nfollowup_seconds: -1",
            "enabled: true\nfollowup_seconds: 1.5",
            "enabled: true\nunknown: 1",
            "enabled: true\nfollowup_seconds: null",
        ] {
            assert!(serde_yaml::from_str::<Policy>(input).is_err(), "{input}");
        }
        for input in [
            "binding_archives: true",
            "followup_seconds: 0",
            "followup_seconds: 604801",
            "epoch: 0",
            "exception_seconds: 1",
            "enabled: true\nexception_seconds: 86401",
            "enabled: false\nreplaces: {test: wrong}",
        ] {
            let settings: Policy = serde_yaml::from_str(input).unwrap();
            assert!(settings.validate(&config).is_err(), "{input}");
        }
        let settings: Policy = serde_yaml::from_str(
            "enabled: true\nbinding_archives: true\nfollowup_seconds: 604800\nexception_seconds: 86400",
        )
        .unwrap();
        let mut config = config;
        config.platform.rollout.enabled = false;
        assert!(settings.validate(&config).is_err());
        config.platform.rollout.enabled = true;
        assert!(settings.validate(&config).is_ok());
    }

    #[tokio::test]
    async fn evidence_pin_binds_catalog_and_mount_but_keeps_grants_live() {
        let temp = tempfile::tempdir().unwrap();
        let config_file = temp.path().join("config.yaml");
        let grants = temp.path().join("grants.yaml");
        let replacement_grants = temp.path().join("other-grants.yaml");
        let workflow = temp.path().join("workflow.yaml");
        fs::write(&config_file, include_str!("../../config.yaml")).unwrap();
        fs::write(&grants, "grants: []").unwrap();
        fs::write(&replacement_grants, "grants: []").unwrap();
        fs::write(&workflow, "name: research").unwrap();

        let mut config = Config::load(&config_file).unwrap();
        config.platform.workflows = BTreeMap::from([("research".into(), workflow.clone())]);
        let mut settings: Settings =
            serde_yaml::from_str(include_str!("../../team.example.yaml")).unwrap();
        settings.source_grants = Some(grants.clone());
        let initial = evidence_policy(&settings, &config, &mut BTreeMap::new())
            .await
            .unwrap();
        fs::write(&grants, "live revision").unwrap();
        assert_eq!(
            initial,
            evidence_policy(&settings, &config, &mut BTreeMap::new())
                .await
                .unwrap()
        );
        settings.source_grants = Some(replacement_grants);
        assert_ne!(
            initial,
            evidence_policy(&settings, &config, &mut BTreeMap::new())
                .await
                .unwrap()
        );
        settings.source_grants = Some(grants);

        config.platform.review_seconds += 1;
        assert_ne!(
            initial,
            evidence_policy(&settings, &config, &mut BTreeMap::new())
                .await
                .unwrap()
        );
        config.platform.review_seconds -= 1;
        fs::write(workflow, "name: updated research").unwrap();
        assert_ne!(
            initial,
            evidence_policy(&settings, &config, &mut BTreeMap::new())
                .await
                .unwrap()
        );
    }
}
