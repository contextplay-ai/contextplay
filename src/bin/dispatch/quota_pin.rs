//! An optional campaign pin binds the full operator-owned regional quota catalog.

use crate::protocol::{Checked, Code, Postgres};
use tokio_postgres::Transaction;

pub(crate) async fn verify(tx: &Transaction<'_>, pg: &Postgres) -> Checked<()> {
    if let Some(expected) = &pg.quota_sha256 {
        let row = tx
            .query_one(
                "SELECT quota_sha256 FROM contextplay_dispatch.quota_pin",
                &[],
            )
            .await?;
        if row.try_get::<_, String>(0)? != *expected {
            return Err(Code::PolicyMismatch);
        }
    }
    Ok(())
}
