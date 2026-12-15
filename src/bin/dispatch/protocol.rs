//! Strict metadata request and operator policy contracts.

use base64::{Engine, engine::general_purpose::STANDARD};
use ed25519_dalek::{Signature, VerifyingKey};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::Read,
    path::{Path, PathBuf},
};
use uuid::{Uuid, Version};

pub(crate) const MAX_DOCUMENT: u64 = 16 * 1024;
pub(crate) const MAX_INTEGER: i64 = (1 << 53) - 1;
const PROOF_FORMAT: &str = "contextplay.dispatch-reconciliation.v1";

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Code {
    InvalidRequest,
    InvalidConfig,
    StorageError,
    LedgerMissing,
    LedgerExists,
    PolicyMismatch,
    RunMismatch,
    RequestMismatch,
    DispatchBlocked,
    BudgetExhausted,
    RateLimited,
    StaleFence,
    UsageMismatch,
    InvalidProof,
    EvidenceReused,
}

impl Code {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::InvalidRequest => "INVALID_REQUEST",
            Self::InvalidConfig => "INVALID_CONFIG",
            Self::StorageError => "STORAGE_ERROR",
            Self::LedgerMissing => "LEDGER_MISSING",
            Self::LedgerExists => "LEDGER_EXISTS",
            Self::PolicyMismatch => "POLICY_MISMATCH",
            Self::RunMismatch => "RUN_MISMATCH",
            Self::RequestMismatch => "REQUEST_MISMATCH",
            Self::DispatchBlocked => "DISPATCH_BLOCKED",
            Self::BudgetExhausted => "BUDGET_EXHAUSTED",
            Self::RateLimited => "RATE_LIMITED",
            Self::StaleFence => "STALE_FENCE",
            Self::UsageMismatch => "USAGE_MISMATCH",
            Self::InvalidProof => "INVALID_PROOF",
            Self::EvidenceReused => "EVIDENCE_REUSED",
        }
    }
}

impl From<rusqlite::Error> for Code {
    fn from(_: rusqlite::Error) -> Self {
        Self::StorageError
    }
}

pub(crate) type Checked<T> = Result<T, Code>;
pub(crate) type Response = Checked<Value>;

pub(crate) fn hash(input: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(input))
}

pub(crate) fn add(left: i64, right: i64) -> Checked<i64> {
    left.checked_add(right)
        .filter(|n| integer(*n))
        .ok_or(Code::BudgetExhausted)
}

fn integer(value: i64) -> bool {
    (0..=MAX_INTEGER).contains(&value)
}

fn id(value: &str) -> bool {
    identifier(value, 128, b"._:-")
}

fn identifier(value: &str, limit: usize, extra: &[u8]) -> bool {
    !value.is_empty()
        && value.len() <= limit
        && value
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || extra.contains(&b))
}

fn environment_name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && matches!(value.as_bytes()[0], b'A'..=b'Z' | b'_')
        && value
            .bytes()
            .all(|b| matches!(b, b'A'..=b'Z' | b'0'..=b'9' | b'_'))
}

fn hex(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn uuid_v4(value: &str) -> bool {
    Uuid::parse_str(value).is_ok_and(|uuid| {
        uuid.get_variant() == uuid::Variant::RFC4122
            && uuid.get_version() == Some(Version::Random)
            && uuid.hyphenated().to_string() == value
    })
}

/// Omission selects the other backend. An explicit null is always a policy error.
fn provided<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Postgres {
    pub(crate) socket_dir: PathBuf,
    pub(crate) port: u16,
    pub(crate) dbname: String,
    pub(crate) user: String,
    pub(crate) authority_id: String,
    #[serde(
        default,
        deserialize_with = "provided",
        skip_serializing_if = "Option::is_none"
    )]
    pub(crate) witness_dir: Option<PathBuf>,
    #[serde(
        default,
        deserialize_with = "provided",
        skip_serializing_if = "Option::is_none"
    )]
    pub(crate) quota_sha256: Option<String>,
}

impl Postgres {
    fn validate(&self) -> Checked<()> {
        let invalid = Code::InvalidConfig;
        let name = |value: &str| {
            identifier(value, 63, b"_-")
                || (value.starts_with('_') && identifier(&format!("x{value}"), 64, b"_-"))
        };
        if !self.socket_dir.is_absolute()
            || !fs::symlink_metadata(&self.socket_dir).is_ok_and(|meta| meta.is_dir())
            || self.port == 0
            || !name(&self.dbname)
            || !name(&self.user)
            || !uuid_v4(&self.authority_id)
            || self.quota_sha256.as_deref().is_some_and(|pin| !hex(pin))
        {
            return Err(invalid);
        }
        if let Some(directory) = &self.witness_dir {
            if !directory.is_absolute()
                || !fs::symlink_metadata(directory).is_ok_and(|m| m.is_dir())
            {
                return Err(invalid);
            }
            private_parent(&directory.join("witness"), invalid)?;
        }
        private_parent(
            &self.socket_dir.join(format!(".s.PGSQL.{}", self.port)),
            invalid,
        )?;
        Ok(())
    }
}

pub(crate) struct Sqlite {
    pub(crate) database: PathBuf,
    pub(crate) checkpoint: PathBuf,
}

pub(crate) enum Storage {
    Sqlite(Sqlite),
    Postgres(Postgres),
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PolicyFields {
    #[serde(
        default,
        deserialize_with = "provided",
        skip_serializing_if = "Option::is_none"
    )]
    database: Option<PathBuf>,
    #[serde(
        default,
        deserialize_with = "provided",
        skip_serializing_if = "Option::is_none"
    )]
    postgres: Option<Postgres>,
    pub(crate) tenant: String,
    pub(crate) project: String,
    pub(crate) workflow: String,
    pub(crate) campaign: String,
    pub(crate) provider: String,
    pub(crate) model: String,
    pub(crate) endpoint: String,
    pub(crate) max_calls: i64,
    pub(crate) max_tokens: i64,
    pub(crate) max_units: i64,
    pub(crate) input_units_per_token: i64,
    pub(crate) output_units_per_token: i64,
    pub(crate) lease_seconds: i64,
    pub(crate) reconcile_key_env: String,
}

pub(crate) struct Policy {
    pub(crate) fields: PolicyFields,
    pub(crate) fingerprint: String,
    pub(crate) signer: VerifyingKey,
}

pub(crate) fn private_file(path: &Path, code: Code) -> Checked<()> {
    let info = fs::symlink_metadata(path).map_err(|_| code)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if info.is_file() && info.mode() & 0o077 == 0 && info.nlink() == 1 {
            return Ok(());
        }
    }
    let _ = info;
    Err(code)
}

pub(crate) fn private_parent(path: &Path, code: Code) -> Checked<PathBuf> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let parent = fs::canonicalize(parent).map_err(|_| code)?;
    let info = fs::metadata(&parent).map_err(|_| code)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if info.is_dir() && info.mode() & 0o077 == 0 {
            return Ok(parent.join(path.file_name().ok_or(code)?));
        }
    }
    let _ = info;
    Err(code)
}

impl Policy {
    pub(crate) fn load(path: &Path, expected: Option<&str>) -> Checked<(Self, Storage)> {
        let invalid = Code::InvalidConfig;
        let path = private_parent(path, invalid)?;
        private_file(&path, invalid)?;
        let file = fs::File::open(&path).map_err(|_| invalid)?;
        let mut yaml = Vec::new();
        file.take(MAX_DOCUMENT + 1)
            .read_to_end(&mut yaml)
            .map_err(|_| invalid)?;
        if yaml.len() as u64 > MAX_DOCUMENT {
            return Err(invalid);
        }
        if expected.is_some_and(|digest| !hex(digest) || digest != hash(&yaml)) {
            return Err(Code::PolicyMismatch);
        }
        let fields: PolicyFields = serde_yaml::from_slice(&yaml).map_err(|_| invalid)?;
        if ![
            &fields.tenant,
            &fields.project,
            &fields.workflow,
            &fields.campaign,
            &fields.provider,
        ]
        .into_iter()
        .all(|s| id(s))
            || !identifier(&fields.model, 128, b"._:-/")
            || !identifier(&fields.endpoint, 512, b"._:/-[]")
            || !environment_name(&fields.reconcile_key_env)
            || ![
                fields.max_calls,
                fields.max_tokens,
                fields.max_units,
                fields.input_units_per_token,
                fields.output_units_per_token,
            ]
            .into_iter()
            .all(integer)
            || fields.max_calls == 0
            || fields.max_tokens == 0
            || !(1..=86_400).contains(&fields.lease_seconds)
        {
            return Err(invalid);
        }
        let key = env::var(&fields.reconcile_key_env).map_err(|_| invalid)?;
        let key: [u8; 32] = STANDARD
            .decode(key)
            .map_err(|_| invalid)?
            .try_into()
            .map_err(|_| invalid)?;
        let signer = VerifyingKey::from_bytes(&key).map_err(|_| invalid)?;
        if signer.is_weak() {
            return Err(invalid);
        }
        if let Some(pg) = fields.postgres.as_ref() {
            if fields.database.is_some() {
                return Err(invalid);
            }
            pg.validate()?;
            let fingerprint = hash(
                serde_json_canonicalizer::to_vec(&(
                    "contextplay.dispatch-postgres.v1",
                    &fields,
                    STANDARD.encode(key),
                ))
                .map_err(|_| invalid)?,
            );
            let store = Storage::Postgres(pg.clone());
            return Ok((
                Self {
                    fields,
                    fingerprint,
                    signer,
                },
                store,
            ));
        }
        // Preserve the canonical policy-v2 document for existing SQLite campaigns.
        let directory = path.parent().ok_or(invalid)?;
        let database = private_parent(
            &directory.join(fields.database.as_ref().ok_or(invalid)?),
            invalid,
        )?;
        let scope = hash(
            serde_json_canonicalizer::to_vec(&(
                "contextplay.dispatch-checkpoint.v1",
                &fields.tenant,
                &fields.project,
                &fields.workflow,
                &fields.campaign,
            ))
            .map_err(|_| invalid)?,
        );
        let checkpoint = directory.join(format!(".contextplay-dispatch-{scope}.sqlite3"));
        let ledger_name = database.to_str().ok_or(invalid)?;
        let checkpoint_name = checkpoint.to_str().ok_or(invalid)?;
        let aliases_store = |name: &str, store: &str| {
            name.strip_prefix(store).is_some_and(|suffix| {
                matches!(suffix, "" | "-journal" | "-wal" | "-shm") || suffix.starts_with("-mj")
            })
        };
        if aliases_store(ledger_name, checkpoint_name)
            || aliases_store(checkpoint_name, ledger_name)
        {
            return Err(invalid);
        }
        let fingerprint = hash(
            serde_json_canonicalizer::to_vec(&(
                "contextplay.dispatch-policy.v2",
                &fields,
                &database,
                &checkpoint,
                STANDARD.encode(key),
            ))
            .map_err(|_| invalid)?,
        );
        Ok((
            Self {
                fields,
                fingerprint,
                signer,
            },
            Storage::Sqlite(Sqlite {
                database,
                checkpoint,
            }),
        ))
    }

    pub(crate) fn cost(&self, input: i64, output: i64) -> Checked<i64> {
        let input = input
            .checked_mul(self.fields.input_units_per_token)
            .ok_or(Code::BudgetExhausted)?;
        let output = output
            .checked_mul(self.fields.output_units_per_token)
            .ok_or(Code::BudgetExhausted)?;
        add(input, output)
    }

    pub(crate) fn verify(&self, proof: &Proof, signature: &str) -> Checked<String> {
        let invalid = Code::InvalidProof;
        if proof.format != PROOF_FORMAT
            || proof.tenant != self.fields.tenant
            || proof.project != self.fields.project
            || proof.workflow != self.fields.workflow
            || proof.campaign != self.fields.campaign
            || !uuid_v4(&proof.intent)
            || !id(&proof.evidence)
            || !integer(proof.input_tokens)
            || !integer(proof.output_tokens)
            || (proof.outcome == Outcome::Absent
                && (proof.input_tokens != 0 || proof.output_tokens != 0))
            || signature.len() != 88
        {
            return Err(invalid);
        }
        let signature = Signature::from_slice(&STANDARD.decode(signature).map_err(|_| invalid)?)
            .map_err(|_| invalid)?;
        let message = serde_json_canonicalizer::to_vec(proof).map_err(|_| invalid)?;
        self.signer
            .verify_strict(&message, &signature)
            .map_err(|_| invalid)?;
        Ok(hash(&proof.evidence))
    }
}

#[derive(Deserialize, Serialize, Clone, Copy, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Outcome {
    Completed,
    Absent,
}

impl Outcome {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::Absent => "absent",
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Proof {
    pub(crate) format: String,
    pub(crate) tenant: String,
    pub(crate) project: String,
    pub(crate) workflow: String,
    pub(crate) campaign: String,
    pub(crate) intent: String,
    pub(crate) evidence: String,
    pub(crate) outcome: Outcome,
    pub(crate) input_tokens: i64,
    pub(crate) output_tokens: i64,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Scope {
    Prompt,
    Workflow,
    Agent,
    Downstream,
}

impl Scope {
    pub(crate) fn as_str(&self) -> &'static str {
        match self {
            Self::Prompt => "prompt",
            Self::Workflow => "workflow",
            Self::Agent => "agent",
            Self::Downstream => "downstream",
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Arm {
    Candidate,
    Baseline,
}

impl Arm {
    pub(crate) fn as_str(&self) -> &'static str {
        match self {
            Self::Candidate => "candidate",
            Self::Baseline => "baseline",
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Reservation {
    pub(crate) run_id: String,
    pub(crate) scope: Scope,
    pub(crate) arm: Arm,
    pub(crate) step: String,
    pub(crate) visit: i64,
    pub(crate) run_digest: String,
    pub(crate) request_digest: String,
    #[serde(default, deserialize_with = "provided")]
    pub(crate) request_bytes: Option<i64>,
    pub(crate) provider: String,
    pub(crate) model: String,
    pub(crate) endpoint: String,
    pub(crate) max_input_tokens: i64,
    pub(crate) max_output_tokens: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Status {
    pub(crate) run_id: Option<String>,
    pub(crate) after: Option<i64>,
    pub(crate) limit: Option<i64>,
    pub(crate) state: Option<String>,
}

impl Status {
    fn validate(&self) -> bool {
        self.run_id.as_ref().is_none_or(|s| id(s))
            && self.after.is_none_or(integer)
            && self.limit.is_none_or(|n| (1..=100).contains(&n))
            && self
                .state
                .as_deref()
                .is_none_or(|s| matches!(s, "pending" | "uncertain" | "completed" | "absent"))
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Request {
    Init {},
    Reserve(Reservation),
    Complete {
        intent: String,
        fence: String,
        input_tokens: i64,
        output_tokens: i64,
    },
    Uncertain {
        intent: String,
        fence: String,
    },
    Status(Status),
    Reconcile {
        proof: Proof,
        signature: String,
    },
}

impl Request {
    pub(crate) fn validate(&self) -> Checked<()> {
        let valid = match self {
            Self::Init {} | Self::Reconcile { .. } => true,
            Self::Reserve(r) => {
                id(&r.run_id)
                    && id(&r.step)
                    && hex(&r.run_digest)
                    && hex(&r.request_digest)
                    && r.request_bytes.is_none_or(|n| n > 0 && integer(n))
                    && integer(r.visit)
                    && r.visit > 0
                    && integer(r.max_input_tokens)
                    && r.max_input_tokens > 0
                    && integer(r.max_output_tokens)
                    && r.max_output_tokens > 0
                    && id(&r.provider)
                    && identifier(&r.model, 128, b"._:-/")
                    && identifier(&r.endpoint, 512, b"._:/-[]")
            }
            Self::Complete {
                intent,
                fence,
                input_tokens,
                output_tokens,
            } => uuid_v4(intent) && hex(fence) && integer(*input_tokens) && integer(*output_tokens),
            Self::Uncertain { intent, fence } => uuid_v4(intent) && hex(fence),
            Self::Status(status) => status.validate(),
        };
        if !valid {
            return Err(Code::InvalidRequest);
        }
        Ok(())
    }
}

/// Lifetime admissions never decrease. Committed totals include live and uncertain holds.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Budget {
    pub(crate) calls: i64,
    pub(crate) admitted_tokens: i64,
    pub(crate) admitted_units: i64,
    pub(crate) committed_tokens: i64,
    pub(crate) committed_units: i64,
}

impl Budget {
    pub(crate) fn reserve(self, policy: &Policy, request: &Reservation) -> Checked<(Self, i64)> {
        if self.committed_tokens < 0
            || self.committed_units < 0
            || self.committed_tokens > self.admitted_tokens
            || self.committed_units > self.admitted_units
            || self.calls < 0
        {
            return Err(Code::StorageError);
        }
        let tokens = add(request.max_input_tokens, request.max_output_tokens)?;
        let units = policy.cost(request.max_input_tokens, request.max_output_tokens)?;
        let next = Self {
            calls: add(self.calls, 1)?,
            admitted_tokens: add(self.admitted_tokens, tokens)?,
            admitted_units: add(self.admitted_units, units)?,
            committed_tokens: add(self.committed_tokens, tokens)?,
            committed_units: add(self.committed_units, units)?,
        };
        if next.calls > policy.fields.max_calls
            || next.committed_tokens > policy.fields.max_tokens
            || next.committed_units > policy.fields.max_units
        {
            return Err(Code::BudgetExhausted);
        }
        Ok((next, units))
    }
}

pub(crate) struct Ceiling {
    pub(crate) input: i64,
    pub(crate) output: i64,
    pub(crate) units: i64,
}

impl Ceiling {
    pub(crate) fn contains(&self, (input, output): (i64, i64)) -> bool {
        integer(input) && integer(output) && input <= self.input && output <= self.output
    }

    pub(crate) fn settlement(
        &self,
        policy: &Policy,
        usage: (i64, i64),
    ) -> Checked<(i64, i64, i64)> {
        if !self.contains(usage) {
            return Err(Code::UsageMismatch);
        }
        let (input, output) = usage;
        let units = policy.cost(input, output)?;
        let released = add(self.input - input, self.output - output)?;
        if self.units != policy.cost(self.input, self.output)? {
            return Err(Code::StorageError);
        }
        Ok((units, released, self.units - units))
    }
}

pub(crate) fn new_permit(now: i64, policy: &Policy) -> Checked<(String, String, i64)> {
    let intent = Uuid::new_v4().to_string();
    let fence = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    Ok((intent, fence, add(now, policy.fields.lease_seconds)?))
}
