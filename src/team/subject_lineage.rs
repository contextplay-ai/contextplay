//! A trusted inventory for subject-exclusive, workflow-sized withdrawals.
use super::*;
use tokio::io::AsyncReadExt;

pub(super) const PROOF: &str = "__team_subject_lineage";
const POLICY_BYTES: u64 = 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inventory {
    version: u8,
    entries: Vec<Entry>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    tenant: String,
    project: String,
    workflow: String,
    subject: String,
    inventory_sha256: String,
    expires_at: u64,
}

fn identifier(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 100
        && !matches!(id, "." | "..")
        && id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c))
}

pub(super) fn valid_subject(subject: &str) -> bool {
    Uuid::parse_str(subject).is_ok_and(|id| {
        id.get_variant() == uuid::Variant::RFC4122
            && id.get_version() == Some(uuid::Version::Random)
            && id.to_string() == subject
    })
}

fn proof(
    bytes: &[u8],
    tenant: &str,
    project: &str,
    workflow: &str,
    subject: &str,
    now: u64,
) -> Option<Value> {
    let Inventory { version, entries } = serde_yaml::from_slice(bytes).ok()?;
    if version != 1 {
        return None;
    }
    let mut workflows = HashSet::new();
    let mut subjects = HashSet::new();
    let mut match_row = None;
    for entry in &entries {
        let scope = (&entry.tenant, &entry.project);
        if !identifier(&entry.tenant)
            || !identifier(&entry.project)
            || !identifier(&entry.workflow)
            || !valid_subject(&entry.subject)
            || entry.inventory_sha256.len() != 64
            || !entry
                .inventory_sha256
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            || !workflows.insert((scope, &entry.workflow))
            || !subjects.insert((scope, &entry.subject))
        {
            return None;
        }
        if entry.tenant == tenant
            && entry.project == project
            && entry.workflow == workflow
            && entry.subject == subject
            && now < entry.expires_at
        {
            match_row = Some(entry);
        }
    }
    let entry = match_row?;
    Some(json!({
        "inventory": entry.inventory_sha256,
        "scope_digest": format!("{:x}", Sha256::digest(json!([tenant, project, workflow, subject]).to_string())),
        "expires_at": entry.expires_at,
    }))
}

impl Team {
    /// Read the operator's current attestation while the project transaction is held.
    pub(super) async fn subject_proof(
        &self,
        access: &Access,
        workflow: &str,
        subject: &str,
    ) -> Option<Value> {
        let path = self.settings.subject_lineage.as_ref()?;
        if !tokio::fs::metadata(path).await.ok()?.is_file() {
            return None;
        }
        let mut bytes = Vec::new();
        tokio::fs::File::open(path)
            .await
            .ok()?
            .take(POLICY_BYTES + 1)
            .read_to_end(&mut bytes)
            .await
            .ok()?;
        if bytes.len() as u64 > POLICY_BYTES {
            return None;
        }
        let now = SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs();
        proof(
            &bytes,
            &access.tenant,
            &self.config.project,
            workflow,
            subject,
            now,
        )
    }
}

pub(super) fn denied() -> Reply {
    (
        StatusCode::FORBIDDEN,
        json!({"code":"SUBJECT_LINEAGE_UNVERIFIED","message":"A current exclusive subject inventory is required"}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    const SUBJECT_A: &str = "c389b56d-53fb-4a6b-bb8a-db9441f24fb9";
    const SUBJECT_B: &str = "14b13773-9a3c-4478-a544-39d691f5fe09";

    fn row(workflow: &str, subject: &str) -> Value {
        json!({"tenant":"lab","project":"studio","workflow":workflow,
            "subject":subject,"inventory_sha256":"a".repeat(64),"expires_at":200})
    }

    fn policy(entries: Vec<Value>) -> Vec<u8> {
        serde_json::to_vec(&json!({"version":1,"entries":entries})).unwrap()
    }

    #[test]
    fn exact_scope_and_expiry_are_required() {
        let bytes = policy(vec![row("alpha", SUBJECT_A), row("beta", SUBJECT_B)]);
        let a = proof(&bytes, "lab", "studio", "alpha", SUBJECT_A, 199).unwrap();
        let b = proof(&bytes, "lab", "studio", "beta", SUBJECT_B, 199).unwrap();
        assert_ne!(a["scope_digest"], b["scope_digest"]);
        assert_eq!(a["inventory"], "a".repeat(64));
        assert!(!a.to_string().contains(SUBJECT_A));
        assert!(proof(&bytes, "lab", "studio", "alpha", SUBJECT_B, 199).is_none());
        assert!(proof(&bytes, "lab", "wrong", "alpha", SUBJECT_A, 199).is_none());
        assert!(proof(&bytes, "other", "studio", "alpha", SUBJECT_A, 199).is_none());
        assert!(proof(&bytes, "lab", "studio", "alpha", SUBJECT_A, 200).is_none());
    }

    #[test]
    fn any_ambiguous_or_unknown_lineage_closes_the_registry() {
        for entry in [
            row("alpha", SUBJECT_B),
            row("beta", SUBJECT_A),
            row("beta", "unknown"),
            row("@slides", SUBJECT_B),
        ] {
            let bytes = policy(vec![row("alpha", SUBJECT_A), entry]);
            assert!(proof(&bytes, "lab", "studio", "alpha", SUBJECT_A, 100).is_none());
        }
    }
}
