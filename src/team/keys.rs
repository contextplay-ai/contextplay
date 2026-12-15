//! Startup validation and durable enrollment for team encryption keys.
use super::{Tenant, secret};
use aes_gcm::{
    Aes256Gcm, KeyInit, Nonce,
    aead::{Aead, Payload},
};
use anyhow::{Result, anyhow, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    fs::{self, File},
    io::Read,
    path::{Path, PathBuf},
};
use tokio_postgres::{GenericClient, Row, Transaction};

const MAX_FILE_BYTES: u64 = 4096;
const MAX_EPOCH: i64 = 9_007_199_254_740_991;
const DOMAIN: &str = "contextplay.team-key.v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Envelope {
    path: PathBuf,
    key_env: String,
    key_id: String,
    epoch: i64,
    sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WrappedKey {
    format: u8,
    tenant: String,
    project: String,
    region: String,
    key_id: String,
    epoch: i64,
    wrapped_key: String,
}

#[derive(PartialEq, Eq)]
struct Pin {
    region: String,
    id: String,
    epoch: i64,
    digest: String,
    kek: Vec<u8>,
}

pub(super) struct Resolved {
    pub(super) cipher: Aes256Gcm,
    tenant: String,
    fingerprint: Vec<u8>,
    envelope: Option<Pin>,
}

fn fingerprint(key: &[u8; 32]) -> Vec<u8> {
    let mut hash = Sha256::new();
    hash.update(b"ContextPlay\0team-key-fingerprint\0v1\0");
    hash.update(key);
    hash.finalize().to_vec()
}

fn read_envelope(path: &Path) -> Result<Vec<u8>> {
    let invalid = || anyhow!("Cannot read team key envelope");
    let meta = fs::symlink_metadata(path).map_err(|_| invalid())?;
    ensure!(
        meta.is_file() && meta.len() <= MAX_FILE_BYTES,
        "Invalid team key envelope file"
    );
    let file = File::open(path).map_err(|_| invalid())?;
    let meta = file.metadata().map_err(|_| invalid())?;
    ensure!(
        meta.is_file() && meta.len() <= MAX_FILE_BYTES,
        "Invalid team key envelope file"
    );
    let mut bytes = Vec::new();
    file.take(MAX_FILE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| invalid())?;
    ensure!(
        bytes.len() as u64 <= MAX_FILE_BYTES,
        "Invalid team key envelope file"
    );
    Ok(bytes)
}

impl Envelope {
    fn validate(&self, region: &str) -> Result<()> {
        ensure!(
            !region.trim().is_empty(),
            "Team key envelopes require an operator region"
        );
        ensure!(
            self.path.is_relative()
                && !self.path.as_os_str().is_empty()
                && !self.key_env.trim().is_empty()
                && (1..=64).contains(&self.key_id.len())
                && self
                    .key_id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
                && (1..=MAX_EPOCH).contains(&self.epoch)
                && self.sha256.len() == 64
                && self
                    .sha256
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
            "Invalid team key envelope policy"
        );
        Ok(())
    }

    fn unwrap(
        &self,
        bytes: &[u8],
        tenant: &str,
        project: &str,
        region: &str,
        kek: &[u8; 32],
    ) -> Result<[u8; 32]> {
        ensure!(
            format!("{:x}", Sha256::digest(bytes)) == self.sha256,
            "Team key envelope digest mismatch"
        );
        let envelope: WrappedKey = serde_json::from_slice(bytes)
            .map_err(|_| anyhow!("Invalid team key envelope document"))?;
        ensure!(
            envelope.format == 1
                && envelope.tenant == tenant
                && envelope.project == project
                && envelope.region == region
                && envelope.key_id == self.key_id
                && envelope.epoch == self.epoch,
            "Team key envelope context mismatch"
        );
        let invalid = || anyhow!("Invalid wrapped team key");
        let wrapped = STANDARD
            .decode(envelope.wrapped_key)
            .map_err(|_| invalid())?;
        ensure!(wrapped.len() == 60, "Invalid wrapped team key");
        let aad = serde_json::to_vec(&(DOMAIN, tenant, project, region, &self.key_id, self.epoch))?;
        Aes256Gcm::new(kek.into())
            .decrypt(
                <&Nonce<_>>::try_from(&wrapped[..12]).map_err(|_| invalid())?,
                Payload {
                    msg: &wrapped[12..],
                    aad: &aad,
                },
            )
            .map_err(|_| invalid())?
            .try_into()
            .map_err(|_| invalid())
    }
}

/// Resolve exactly one key source and reject duplicate key material in this installation.
pub(super) fn resolve(
    tenant: &Tenant,
    project: &str,
    region: &str,
    directory: &Path,
    keys: &mut HashSet<[u8; 32]>,
) -> Result<Resolved> {
    let (key, envelope) = match (&tenant.key_env, &tenant.envelope) {
        (Some(variable), None) => (
            secret(variable).map_err(|_| anyhow!("Invalid team data key secret"))?,
            None,
        ),
        (None, Some(envelope)) => {
            envelope.validate(region)?;
            let kek = secret(&envelope.key_env)
                .map_err(|_| anyhow!("Invalid team wrapping key secret"))?;
            ensure!(keys.insert(kek), "Team key material must be distinct");
            let bytes = read_envelope(&directory.join(&envelope.path))?;
            let key = envelope.unwrap(&bytes, &tenant.name, project, region, &kek)?;
            let pin = Pin {
                region: region.to_owned(),
                id: envelope.key_id.clone(),
                epoch: envelope.epoch,
                digest: envelope.sha256.clone(),
                kek: fingerprint(&kek),
            };
            (key, Some(pin))
        }
        _ => return Err(anyhow!("Configure exactly one team key source")),
    };
    ensure!(keys.insert(key), "Team key material must be distinct");
    Ok(Resolved {
        cipher: Aes256Gcm::new(&key.into()),
        tenant: tenant.name.clone(),
        fingerprint: fingerprint(&key),
        envelope,
    })
}

struct Binding {
    fingerprint: Vec<u8>,
    envelope: Option<Pin>,
}

async fn read_binding(db: &impl GenericClient, scope: &str) -> Result<Option<Binding>> {
    let row = db
        .query_opt(
            "SELECT key_fingerprint, region, key_id, epoch, envelope_sha256, kek_fingerprint
             FROM cp_team_key_bindings WHERE scope = $1",
            &[&scope],
        )
        .await?;
    row.as_ref().map(Binding::from_row).transpose()
}

impl Binding {
    fn from_row(row: &Row) -> Result<Self> {
        let envelope = match (
            row.try_get(1)?,
            row.try_get(2)?,
            row.try_get(3)?,
            row.try_get(4)?,
            row.try_get(5)?,
        ) {
            (None, None, None, None, None) => None,
            (Some(region), Some(id), Some(epoch), Some(digest), Some(kek)) => Some(Pin {
                region,
                id,
                epoch,
                digest,
                kek,
            }),
            _ => return Err(anyhow!("Invalid team key binding")),
        };
        Ok(Self {
            fingerprint: row.try_get(0)?,
            envelope,
        })
    }
}

async fn enroll(
    tx: &Transaction<'_>,
    fingerprint: &[u8],
    owner: &str,
    purpose: &str,
) -> Result<()> {
    tx.execute(
        "INSERT INTO cp_team_key_material (fingerprint, scope, purpose)
         VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
        &[&fingerprint, &owner, &purpose],
    )
    .await?;
    let enrolled = tx
        .query_opt(
            "SELECT 1 FROM cp_team_key_material WHERE fingerprint = $1 AND scope = $2 AND purpose = $3",
            &[&fingerprint, &owner, &purpose],
        )
        .await?;
    ensure!(
        enrolled.is_some(),
        "Team key material is already enrolled for a different purpose or owner"
    );
    Ok(())
}

/// Record signing as a separate use of key material across projects.
pub(super) async fn bind_signer(tx: &Transaction<'_>, signing: &[u8; 32]) -> Result<()> {
    enroll(tx, &fingerprint(signing), "service", "signing").await
}

impl Resolved {
    /// Check whether a connection still uses the exact enrolled key version.
    pub(super) async fn matches(&self, db: &impl GenericClient, scope: &str) -> Result<bool> {
        Ok(read_binding(db, scope).await?.is_some_and(|binding| {
            self.fingerprint == binding.fingerprint && self.envelope == binding.envelope
        }))
    }

    /// Establish or advance the binding while the startup transaction holds the project lock.
    pub(super) async fn bind(&self, tx: &Transaction<'_>, scope: &str) -> Result<()> {
        let previous = read_binding(tx, scope).await?;
        if let Some(previous) = &previous {
            ensure!(
                self.fingerprint == previous.fingerprint,
                "Team data key does not match its binding"
            );
            if let Some(old) = &previous.envelope {
                let next = self
                    .envelope
                    .as_ref()
                    .ok_or_else(|| anyhow!("Team key envelope downgrade denied"))?;
                if next == old {
                    return Ok(());
                }
                ensure!(
                    next.region == old.region
                        && next.epoch > old.epoch
                        && next.id != old.id
                        && next.kek != old.kek,
                    "Invalid team key envelope rotation"
                );
            }
        }
        if let Some(next) = &self.envelope {
            // The startup transaction also holds the installation-wide schema lock.
            // A shared legacy key cannot become an envelope key in either scope.
            let shared = tx
                .query_opt(
                    "SELECT 1 FROM cp_team_key_bindings
                 WHERE key_fingerprint = $1 AND scope <> $2 LIMIT 1",
                    &[&self.fingerprint, &scope],
                )
                .await?;
            ensure!(
                shared.is_none(),
                "Team data key is bound to another project"
            );
            tx.execute(
                "UPDATE cp_team_key_material SET scope = $2, purpose = 'data'
                 WHERE fingerprint = $1 AND scope = $3 AND purpose = 'legacy_data'",
                &[&self.fingerprint, &scope, &self.tenant],
            )
            .await?;
            enroll(tx, &self.fingerprint, scope, "data").await?;
            enroll(tx, &next.kek, scope, "wrapping").await?;
            let inserted = tx
                .execute(
                    "INSERT INTO cp_team_key_history (scope, key_id, epoch, kek_fingerprint)
                 VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                    &[&scope, &next.id, &next.epoch, &next.kek],
                )
                .await?;
            ensure!(
                inserted == 1,
                "Team key envelope version or wrapping key has already been used"
            );
        } else {
            enroll(tx, &self.fingerprint, &self.tenant, "legacy_data").await?;
        }
        let (region, id, epoch, digest, kek) = match &self.envelope {
            Some(next) => (
                Some(&next.region),
                Some(&next.id),
                Some(next.epoch),
                Some(&next.digest),
                Some(&next.kek),
            ),
            None => (None, None, None, None, None),
        };
        tx.execute(
            "INSERT INTO cp_team_key_bindings
                (scope, key_fingerprint, region, key_id, epoch, envelope_sha256, kek_fingerprint)
             VALUES ($1, $2, $3, $4, $5, $6, $7)
             ON CONFLICT (scope) DO UPDATE SET
                region = excluded.region, key_id = excluded.key_id, epoch = excluded.epoch,
                envelope_sha256 = excluded.envelope_sha256, kek_fingerprint = excluded.kek_fingerprint",
            &[&scope, &self.fingerprint, &region, &id, &epoch, &digest, &kek],
        )
        .await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    const DATA_KEY: [u8; 32] = [11; 32];
    const WRAPPING_KEY: [u8; 32] = [29; 32];

    fn fixture() -> (Envelope, Value) {
        let nonce = [7; 12];
        let aad = br#"["contextplay.team-key.v1","design","slides","local-east","initial",1]"#;
        let ciphertext = Aes256Gcm::new(&WRAPPING_KEY.into())
            .encrypt(
                (&nonce).into(),
                Payload {
                    msg: &DATA_KEY,
                    aad,
                },
            )
            .unwrap();
        let envelope = json!({
            "format": 1, "tenant": "design", "project": "slides", "region": "local-east",
            "key_id": "initial", "epoch": 1,
            "wrapped_key": STANDARD.encode([nonce.as_slice(), &ciphertext].concat()),
        });
        let config = Envelope {
            path: PathBuf::from("keys/design.json"),
            key_env: String::from("LOCAL_WRAPPING_KEY"),
            key_id: String::from("initial"),
            epoch: 1,
            sha256: digest(&serde_json::to_vec(&envelope).unwrap()),
        };
        (config, envelope)
    }

    fn digest(bytes: &[u8]) -> String {
        format!("{:x}", Sha256::digest(bytes))
    }

    #[test]
    fn authenticates_exact_bytes_and_scope() {
        let (config, envelope) = fixture();
        let bytes = serde_json::to_vec(&envelope).unwrap();
        assert!(config.validate("local-east").is_ok());
        assert_eq!(
            config
                .unwrap(&bytes, "design", "slides", "local-east", &WRAPPING_KEY)
                .unwrap(),
            DATA_KEY
        );
        for (tenant, project, region) in [
            ("other", "slides", "local-east"),
            ("design", "other", "local-east"),
            ("design", "slides", "local-west"),
        ] {
            assert!(
                config
                    .unwrap(&bytes, tenant, project, region, &WRAPPING_KEY)
                    .is_err()
            );
        }
        assert!(
            config
                .unwrap(&bytes, "design", "slides", "local-east", &[0; 32])
                .is_err()
        );
        let mut different_bytes = bytes;
        different_bytes.push(b'\n');
        assert!(
            config
                .unwrap(
                    &different_bytes,
                    "design",
                    "slides",
                    "local-east",
                    &WRAPPING_KEY
                )
                .is_err()
        );
    }

    #[test]
    fn rejects_relabeling_even_when_document_and_policy_agree() {
        let (mut config, mut envelope) = fixture();
        envelope["region"] = json!("local-west");
        envelope["key_id"] = json!("next");
        envelope["epoch"] = json!(2);
        config.key_id = String::from("next");
        config.epoch = 2;
        let bytes = serde_json::to_vec(&envelope).unwrap();
        config.sha256 = digest(&bytes);
        assert!(
            config
                .unwrap(&bytes, "design", "slides", "local-west", &WRAPPING_KEY)
                .is_err()
        );
    }

    #[test]
    fn rejects_unknown_and_duplicate_document_members() {
        let (mut config, envelope) = fixture();
        let body = serde_json::to_string(&envelope).unwrap();
        for prefix in [r#""unexpected":false,"#, r#""tenant":"design","#] {
            let body = format!("{{{prefix}{}", &body[1..]);
            config.sha256 = digest(body.as_bytes());
            assert!(
                config
                    .unwrap(
                        body.as_bytes(),
                        "design",
                        "slides",
                        "local-east",
                        &WRAPPING_KEY
                    )
                    .is_err()
            );
        }
    }

    #[test]
    fn rejects_bad_policy_and_non_regular_or_large_files() {
        let (mut config, _) = fixture();
        assert!(config.validate(" ").is_err());
        config.epoch = MAX_EPOCH + 1;
        assert!(config.validate("local-east").is_err());
        config.epoch = MAX_EPOCH;
        assert!(config.validate("local-east").is_ok());
        config.key_id = String::from("invalid/id");
        assert!(config.validate("local-east").is_err());
        let folder = tempfile::tempdir().unwrap();
        assert!(read_envelope(folder.path()).is_err());
        let file = folder.path().join("envelope.json");
        fs::write(&file, [b' '; MAX_FILE_BYTES as usize]).unwrap();
        assert_eq!(read_envelope(&file).unwrap().len(), MAX_FILE_BYTES as usize);
        fs::write(&file, [b' '; MAX_FILE_BYTES as usize + 1]).unwrap();
        assert!(read_envelope(&file).is_err());
    }
}
