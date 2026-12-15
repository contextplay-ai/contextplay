//! Bind project access to the cell and epoch accepted at process startup.
use super::*;
use tokio_postgres::GenericClient;

#[derive(Debug)]
pub(super) struct Unavailable;

impl std::fmt::Display for Unavailable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Placement is unavailable for this destination")
    }
}

pub(super) fn unavailable() -> Response {
    let mut response = error(
        StatusCode::SERVICE_UNAVAILABLE,
        "PLACEMENT_UNAVAILABLE",
        "Refresh the signed route or wait for the assigned cell. Do not switch regions.",
    );
    response.headers_mut().insert("retry-after", 1u32.into());
    response
}

/// A caller may narrow admission to a signed epoch. A header alone grants no authority.
pub(super) fn matches_epoch(headers: &HeaderMap, epoch: i64) -> bool {
    let mut values = headers.get_all("x-contextplay-placement-epoch").iter();
    let Some(value) = values.next() else {
        return true;
    };
    epoch > 0 && values.next().is_none() && value.as_bytes() == epoch.to_string().as_bytes()
}

impl Team {
    /// The scoped client holds its shared ownership lock until the session ends.
    pub(super) async fn scoped(&self, scope: &str) -> Result<Client> {
        let client = self.control_db().await?;
        placement::connect(self, &client, scope)
            .await
            .context(Unavailable)?;
        Ok(client)
    }

    /// Bind a caller's signed workspace record to the credential before accepting input.
    pub(super) async fn confirm_route(
        &self,
        scope: &str,
        value: &axum::http::HeaderValue,
    ) -> Result<()> {
        let hash = value.to_str()?;
        ensure!(hash.len() == 64, "Invalid placement digest");
        let db = Self::open_database(&self.database).await?;
        placement::check_hash(self, scope, &db, hash)
            .await
            .context(Unavailable)
    }

    /// A short preflight never retains a lock while a remote caller uploads a body.
    pub(super) async fn check_destination(&self, scope: &str) -> Result<()> {
        let db = Self::open_database(&self.database).await?;
        placement::recheck(self, scope, &db)
            .await
            .context(Unavailable)
    }

    /// The shared session lock rules out a concurrent transfer, including initial
    /// enrollment. Recheck the signed deadline after any project, grant or audit wait.
    pub(super) async fn check_placement(&self, db: &impl GenericClient, scope: &str) -> Result<()> {
        if self.settings.placement.is_some() {
            placement::recheck(self, scope, db)
                .await
                .context(Unavailable)?;
        }
        Ok(())
    }

    pub(super) async fn commit_scoped(&self, tx: Transaction<'_>, scope: &str) -> Result<()> {
        self.check_placement(&tx, scope).await?;
        tx.commit().await?;
        Ok(())
    }
}
