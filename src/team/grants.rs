//! Optional operator-owned, live source grants. Never accept a grant from a client.
use super::*;
use std::collections::BTreeSet;

/// Reserved source outside the allowed registered workflow ID alphabet.
pub(super) const SLIDES: &str = "@slides";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Grants {
    grants: Vec<Grant>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
    tenant: String,
    project: String,
    workflow: String,
    region: String,
    actors: Vec<String>,
    expires_at: u64,
}

impl Grants {
    /// Apply a workflow-wide grant to the manifest and all its descendants.
    pub(super) fn permits(&self, team: &Team, access: &Access, workflow: &str) -> bool {
        let Ok(now) = SystemTime::now().duration_since(UNIX_EPOCH) else {
            return false;
        };
        self.grants
            .iter()
            .any(|g| g.workflow == workflow && g.permits(team, access, now.as_secs()))
    }

    /// Collect only the workflows authorized for this actor and project right now.
    pub(super) fn permitted_workflows(&self, team: &Team, access: &Access) -> BTreeSet<String> {
        let Ok(now) = SystemTime::now().duration_since(UNIX_EPOCH) else {
            return BTreeSet::new();
        };
        self.grants
            .iter()
            .filter(|g| g.permits(team, access, now.as_secs()))
            .map(|g| g.workflow.clone())
            .collect()
    }
}

impl Grant {
    fn permits(&self, team: &Team, access: &Access, now: u64) -> bool {
        self.tenant == access.tenant
            && self.project == team.config.project
            && self.region == team.settings.region
            && self.actors.contains(&access.actor)
            && now < self.expires_at
    }
}

impl Team {
    /// An absent policy is for synthetic demos. If configured, fail closed on missing or invalid content.
    pub(super) async fn grants(&self) -> Option<Grants> {
        let path = self.settings.source_grants.as_ref()?;
        let bytes = self
            .settings
            .collector
            .authority(async { tokio::fs::read(path).await.ok() })
            .await;
        let policy = bytes.and_then(|bytes| serde_yaml::from_slice::<Grants>(&bytes).ok());
        Some(policy.unwrap_or_else(|| Grants { grants: Vec::new() }))
    }

    pub(super) async fn component_visibility(
        &self,
        access: &Access,
        tombstoned: &BTreeSet<String>,
    ) -> Option<BTreeSet<String>> {
        self.grants().await.map(|policy| {
            let mut visible = policy.permitted_workflows(self, access);
            visible.retain(|id| id != SLIDES && !tombstoned.contains(id));
            visible
        })
    }

    pub(super) async fn permitted(&self, access: &Access, workflow: &str) -> bool {
        self.grants()
            .await
            .is_none_or(|policy| policy.permits(self, access, workflow))
    }
}

pub(super) fn denied() -> Reply {
    (
        StatusCode::FORBIDDEN,
        json!({"code":"SOURCE_DENIED","message":"A current workflow source grant in this region is required"}),
    )
}

pub(super) enum Read {
    Resource,
    Projected,
    Catalog,
    Job,
}

pub(super) async fn record_read(
    tx: &Transaction<'_>,
    a: &Access,
    workflow: &str,
    source: Read,
) -> Result<()> {
    let (kind, projected) = match source {
        Read::Resource => ("resource", false),
        Read::Projected => ("resource", true),
        Read::Catalog => ("catalog", false),
        Read::Job => ("job", false),
    };
    tx.execute(
        "INSERT INTO cp_access(scope,actor,workflow,kind,via_projection) VALUES($1,$2,$3,$4,$5)",
        &[&a.scope, &a.actor, &workflow, &kind, &projected],
    )
    .await?;
    Ok(())
}
