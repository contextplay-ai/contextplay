//! Authorized immutable registration reads independent of capture publication.
use super::*;

/// This optimization never serves changing resources, release pins or lists.
pub(super) fn detail(post: bool, path: &str) -> Option<&str> {
    if post {
        return None;
    }
    let workflow = path.strip_prefix("platform/workflows/")?;
    (!workflow.is_empty() && !workflow.contains('/')).then_some(workflow)
}

impl Team {
    /// Return a complete authorized response, or release KEY SHARE and let
    /// normal discovery read the authoritative project snapshot on a miss.
    pub(super) async fn read_registration(
        &self,
        db: &mut Client,
        a: &Access,
        workflow: &str,
    ) -> Result<Option<Reply>> {
        if !platform::allowed(a, false, &format!("platform/workflows/{workflow}")) {
            return Ok(Some((
                StatusCode::FORBIDDEN,
                json!({"code":"FORBIDDEN","message":"No permission for this operation"}),
            )));
        }
        let tx = db.transaction().await?;
        let object: Option<String> = tx
            .query_one(
                "SELECT object_id FROM cp_projects WHERE scope=$1 FOR KEY SHARE",
                &[&a.scope],
            )
            .await?
            .get(0);
        self.check_placement(&tx, &a.scope).await?;
        self.check_governance(&tx, &a.scope).await?;
        intake::check(self, &tx, &a.scope).await?;
        if !self.current(a, false).await {
            return Ok(Some(authorization::revoked()));
        }
        if !self.source_permitted(&tx, a, workflow).await? {
            return Ok(Some(grants::denied()));
        }
        if tx
            .query_opt(
                "SELECT 1 FROM cp_platform_tombstones WHERE scope=$1 AND workflow=$2",
                &[&a.scope, &workflow],
            )
            .await?
            .is_some()
        {
            return Ok(Some(rejected(
                "WORKFLOW_ERASED",
                "This workflow was permanently erased",
            )));
        }
        if object.is_none() {
            tx.rollback().await?;
            return Ok(None);
        }
        let authority = self.governance_roster(&a.scope, workflow).await;
        let Some(record) = registry::lookup(self, &tx, a, workflow).await? else {
            tx.rollback().await?;
            return Ok(None);
        };
        grants::record_read(&tx, a, workflow, grants::Read::Projected).await?;
        // The audit can wait for storage. Check live authority after that wait,
        // and keep the project fence until the mandatory audit is durable.
        if !self.current(a, false).await
            || (authority.is_some()
                && authority != self.governance_roster(&a.scope, workflow).await)
        {
            return Ok(Some(authorization::revoked()));
        }
        if !self.source_permitted(&tx, a, workflow).await? {
            return Ok(Some(grants::denied()));
        }
        self.commit_scoped(tx, &a.scope).await?;
        Ok(Some((StatusCode::OK, record)))
    }
}
