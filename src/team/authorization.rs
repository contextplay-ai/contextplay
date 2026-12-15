//! Bind transport credentials to operator-owned identities, including queued work.
use super::*;
use std::collections::{BTreeSet, HashMap};

pub(super) fn sensitive(post: bool, path: &str) -> bool {
    post && (matches!(path, "approvals" | MOVE)
        || matches!(
            path.split('/').collect::<Vec<_>>().as_slice(),
            [
                "platform",
                "workflows",
                _,
                "reviews"
                    | "transitions"
                    | "erase"
                    | "subject-erase"
                    | "revision-scan"
                    | "revision-collect"
                    | "revoke"
                    | "signoffs"
                    | "binding-decisions"
                    | "followups"
                    | "exceptions"
                    | "exception-decisions"
            ]
        ))
}

pub(super) fn revoked() -> Reply {
    (
        StatusCode::UNAUTHORIZED,
        json!({"code":"ACCESS_REVOKED","message":"The current authorization is no longer valid"}),
    )
}

pub(super) async fn public(State(team): State<Arc<Team>>) -> Response {
    let mut value = team
        .settings
        .federation
        .as_ref()
        .map_or_else(|| json!({"browser":null}), identity::Federation::public);
    value["project"] = json!(team.config.project);
    let mut response = Json(value).into_response();
    response
        .headers_mut()
        .insert("cache-control", "no-store".parse().unwrap());
    response
}

impl Team {
    /// Make an actor a stable identity, not a reusable alias for old receipts.
    pub(super) async fn bind_members(
        tx: &Transaction<'_>,
        settings: &Settings,
        project: &str,
    ) -> Result<()> {
        let mut organizations = HashMap::new();
        for tenant in &settings.tenants {
            let scope = json!([tenant.name, project]).to_string();
            let mut tenant_org = None;
            for member in &tenant.members {
                let Some(f) = &settings.federation else {
                    ensure!(
                        tx.query_opt(
                            "SELECT 1 FROM cp_federated_members WHERE scope=$1 LIMIT 1",
                            &[&scope]
                        )
                        .await?
                        .is_none(),
                        "Federated projects cannot reopen using static credentials"
                    );
                    break;
                };
                let principal = member.identity.as_ref().context("Missing principal")?;
                let org = &principal.organization;
                ensure!(
                    tenant_org.replace(org).is_none_or(|old| old == org)
                        && organizations
                            .insert(org, &tenant.name)
                            .is_none_or(|old| old == &tenant.name),
                    "Use one distinct organization per tenant"
                );
                if member.actor == tenant.members[0].actor {
                    let org_digest =
                        Sha256::digest(serde_json::to_vec(&json!([f.issuer, org]))?).to_vec();
                    let row=tx.query_opt("INSERT INTO cp_federated_organizations(scope,project,organization) VALUES($1,$2,$3)
                         ON CONFLICT(scope) DO UPDATE SET organization=excluded.organization
                         WHERE cp_federated_organizations.organization=excluded.organization RETURNING 1",
                        &[&scope,&project,&org_digest]).await?;
                    ensure!(
                        row.is_some(),
                        "A project cannot be reassigned to another organization"
                    );
                }
                let subject = Sha256::digest(serde_json::to_vec(&json!([
                    f.issuer,
                    org,
                    principal.subject
                ]))?)
                .to_vec();
                let binding =
                    Sha256::digest(serde_json::to_vec(&json!([f.issuer, principal]))?).to_vec();
                let saved=tx.query_opt("INSERT INTO cp_federated_members(scope,actor,project,subject,binding) VALUES($1,$2,$3,$4,$5)
                    ON CONFLICT(scope,actor) DO UPDATE SET binding=excluded.binding WHERE cp_federated_members.binding=excluded.binding
                    RETURNING 1",&[&scope,&member.actor,&project,&subject,&binding]).await?;
                ensure!(
                    saved.is_some(),
                    "An existing actor cannot be assigned a different principal"
                );
            }
        }
        Ok(())
    }

    pub(super) async fn authenticate(&self, headers: &HeaderMap) -> Option<Access> {
        let mut values = headers.get_all("authorization").iter();
        let token = values.next()?.to_str().ok()?.strip_prefix("Bearer ")?;
        if token.is_empty() || values.next().is_some() {
            return None;
        }
        if let Some(f) = &self.settings.federation {
            let session = self
                .settings
                .collector
                .authority(f.authenticate(token, &self.config.project))
                .await?;
            let mut access = self
                .members
                .iter()
                .find(|a| a.identity.as_ref().is_some_and(|p| session.matches(p)))?
                .clone();
            access.session = Some(session);
            Some(access)
        } else {
            let hash: [u8; 32] = Sha256::digest(token).into();
            self.members.iter().find(|a| a.token == Some(hash)).cloned()
        }
    }

    pub(super) async fn current(&self, a: &Access, step_up: bool) -> bool {
        match (&self.settings.federation, &a.identity, &a.session) {
            (None, None, None) => a.token.is_some(),
            (Some(f), Some(p), Some(session)) => {
                (!step_up || p.kind == "human")
                    && session.matches(p)
                    && self
                        .settings
                        .collector
                        .authority(f.current(session, step_up))
                        .await
            }
            _ => false,
        }
    }

    /// Never recover a bearer or accept authorization fields from the request body.
    pub(super) async fn resume_access(
        &self,
        scope: &str,
        actor: &str,
        payload: &Value,
    ) -> Option<Access> {
        let mut a = self
            .members
            .iter()
            .find(|a| a.scope == scope && a.actor == actor && a.can("replay") && a.can("payload"))?
            .clone();
        if let Some(delegation) = payload.get("delegation") {
            if delegation["actor"] != actor || self.settings.federation.is_none() {
                return None;
            }
            a.session = Some(serde_json::from_value(delegation["session"].clone()).ok()?);
        }
        self.current(&a, false).await.then_some(a)
    }

    /// Load eligible reviewers for the scope and workflow from the current identity and grants.
    pub(super) async fn reviewers(&self, scope: &str, workflow: &str) -> Option<BTreeSet<String>> {
        let policy = self.grants().await;
        self.reviewers_with_grants(scope, workflow, policy.as_ref())
            .await
    }

    /// Compute reviewer eligibility against a grant snapshot already read for admission.
    pub(super) async fn reviewers_with_grants(
        &self,
        scope: &str,
        workflow: &str,
        policy: Option<&grants::Grants>,
    ) -> Option<BTreeSet<String>> {
        let names = if let Some(federation) = &self.settings.federation {
            Some(
                self.settings
                    .collector
                    .authority(federation.reviewers(&self.members, scope))
                    .await?,
            )
        } else {
            None
        };
        Some(
            self.members
                .iter()
                .filter(|m| {
                    m.scope == scope
                        && m.can("reviewer")
                        && names
                            .as_ref()
                            .map_or_else(|| m.token.is_some(), |names| names.contains(&m.actor))
                        && (workflow == grants::SLIDES || m.can("payload"))
                        && policy.is_none_or(|g| g.permits(self, m, workflow))
                })
                .map(|m| m.actor.clone())
                .collect(),
        )
    }

    /// Record only known local actors and closed-vocabulary decisions.
    pub(super) async fn denied(&self, a: &Access, post: bool, code: &'static str) {
        let action = if post { "write" } else { "read" };
        let record = async {
            let db = self.scoped(&a.scope).await?;
            db.execute(
                "INSERT INTO cp_denials(scope,actor,action,code) VALUES($1,$2,$3,$4)",
                &[&a.scope, &a.actor, &action, &code],
            )
            .await?;
            Ok::<_, anyhow::Error>(())
        };
        if !matches!(
            tokio::time::timeout(
                std::time::Duration::from_millis(self.config.worker.timeout_ms),
                record
            )
            .await,
            Ok(Ok(()))
        ) {
            eprintln!("ContextPlay could not persist an access denial");
        }
    }
}

/// Verify the interactive client before displaying a federated workspace.
pub(super) async fn session(State(team): State<Arc<Team>>, headers: HeaderMap) -> Response {
    if let Some(f) = &team.settings.federation
        && let Some(a) = team.authenticate(&headers).await
        && let Some(ref p) = a.identity
        && f.browser_session(p)
        && let Some(ref verified) = a.session
    {
        if team.check_destination(&a.scope).await.is_err() {
            return placement_guard::unavailable();
        }
        let mut response=Json(json!({"actor":a.actor,"tenant":a.tenant,"project":team.config.project,"expires_at":verified.expires_at()})).into_response();
        response
            .headers_mut()
            .insert("cache-control", "private, no-store".parse().unwrap());
        return response;
    }
    error(
        StatusCode::UNAUTHORIZED,
        "UNAUTHORIZED",
        "A valid browser access token is required",
    )
}
