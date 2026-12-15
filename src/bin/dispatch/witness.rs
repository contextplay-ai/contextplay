//! Optional single-host continuity check for an independently restored PostgreSQL database.
//! Lock the local row before the remote campaign and acknowledge only after both commits.

use crate::protocol::{Checked, Code, MAX_INTEGER, Policy, Postgres, hash, private_parent};
use rusqlite::{Connection, OpenFlags, params};
use std::{fs, time::Duration};

pub(crate) struct Witness {
    connection: Option<Connection>,
    current: Option<(i64, String)>,
}

impl Witness {
    pub(crate) fn open(policy: &Policy, pg: &Postgres, initializing: bool) -> Checked<Self> {
        let Some(directory) = &pg.witness_dir else {
            return Ok(Self {
                connection: None,
                current: None,
            });
        };
        let fields = &policy.fields;
        let scope = hash(
            serde_json_canonicalizer::to_vec(&(
                "contextplay.dispatch-witness.v1",
                &pg.authority_id,
                &fields.tenant,
                &fields.project,
                &fields.workflow,
                &fields.campaign,
            ))
            .map_err(|_| Code::InvalidConfig)?,
        );
        let path = private_parent(
            &directory.join(format!("{scope}.sqlite3")),
            Code::StorageError,
        )?;
        if initializing {
            // Claim the slot before remote initialization. An interrupted init requires review.
            #[cfg(unix)]
            crate::ledger::create_store(&path)?;
            #[cfg(not(unix))]
            return Err(Code::InvalidConfig);
            fs::File::open(directory)
                .and_then(|file| file.sync_all())
                .map_err(|_| Code::StorageError)?;
        }
        crate::ledger::check_store_file(&path)?;
        let db = Connection::open_with_flags(
            &path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
        )?;
        db.busy_timeout(Duration::from_secs(2))?;
        // A Connection dropped before advance rolls back and releases this transaction.
        db.execute_batch(
            "PRAGMA trusted_schema=OFF; PRAGMA synchronous=EXTRA;
                          PRAGMA fullfsync=ON; BEGIN IMMEDIATE;",
        )?;
        if db.query_row("PRAGMA journal_mode", [], |row| row.get::<_, String>(0))? != "delete" {
            return Err(Code::StorageError);
        }
        let current = if initializing {
            db.execute_batch(
                "CREATE TABLE position (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                policy TEXT NOT NULL, generation INTEGER NOT NULL, nonce TEXT NOT NULL
            ) STRICT;",
            )?;
            db.execute(
                "INSERT INTO position VALUES (1,?1,0,'')",
                [&policy.fingerprint],
            )?;
            None
        } else {
            let (fingerprint, generation, nonce): (String, i64, String) = db.query_row(
                "SELECT policy,generation,nonce FROM position WHERE singleton=1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )?;
            if fingerprint != policy.fingerprint {
                return Err(Code::PolicyMismatch);
            }
            if !(1..=MAX_INTEGER).contains(&generation) || nonce.is_empty() {
                return Err(Code::StorageError);
            }
            Some((generation, nonce))
        };
        Ok(Self {
            connection: Some(db),
            current,
        })
    }

    pub(crate) fn enabled(&self) -> bool {
        self.connection.is_some()
    }

    pub(crate) fn current(&self) -> Option<(i64, &str)> {
        self.current
            .as_ref()
            .map(|(generation, nonce)| (*generation, nonce.as_str()))
    }

    /// A remote commit can survive a lost local acknowledgement. Never issue its permit twice.
    pub(crate) fn advance(&mut self, generation: i64, nonce: &str) -> Checked<()> {
        let Some(db) = self.connection.take() else {
            return Ok(());
        };
        if !(1..=MAX_INTEGER).contains(&generation)
            || nonce.is_empty()
            || self.current().is_some_and(|(old, value)| {
                generation < old || (generation == old && value != nonce)
            })
        {
            return Err(Code::StorageError);
        }
        if db.execute(
            "UPDATE position SET generation=?1,nonce=?2 WHERE singleton=1",
            params![generation, nonce],
        )? != 1
        {
            return Err(Code::StorageError);
        }
        db.execute_batch("COMMIT;")?;
        Ok(())
    }
}
