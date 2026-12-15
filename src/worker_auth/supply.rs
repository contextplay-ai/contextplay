//! Offline admission of a staged build. The operator retains control of the
//! host, interpreter installation, stdlib and read-only artifact mounts.
use super::*;
use crate::core::WorkerAdmission;
use serde::de::DeserializeOwned;
use std::collections::BTreeSet;

#[derive(Debug, Clone, Eq, PartialEq, serde::Serialize)]
pub(crate) struct Trust {
    pub digest: String,
    build_sha256: String,
    review_sha256: String,
    tier: &'static str,
    pub expires_at: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Build {
    format: String,
    builder: String,
    source_revision: String,
    expires_at: u64,
    interpreter: String,
    package_sha256: String,
    dependencies_sha256: String,
    lock_sha256: String,
    components: Vec<Component>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Component {
    name: String,
    version: String,
    metadata_sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Review {
    format: String,
    build_sha256: String,
    scanner: String,
    scanned_at: u64,
    expires_at: u64,
    critical: u64,
    high: u64,
    tier: String,
    entries: [String; 2],
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Revocations {
    revoked_builds: Vec<String>,
}

fn record(path: &Path) -> Result<Vec<u8>> {
    use std::io::Read;
    const LIMIT: u64 = 1024 * 1024;
    if !path.is_file() {
        return Err(denied());
    }
    let mut bytes = vec![];
    fs::File::open(path)
        .and_then(|f| f.take(LIMIT + 1).read_to_end(&mut bytes))
        .map_err(|_| denied())?;
    if bytes.len() as u64 > LIMIT {
        return Err(denied());
    }
    Ok(bytes)
}

fn signed<T: DeserializeOwned>(path: &Path, variable: &str) -> Result<(T, String, VerifyingKey)> {
    let raw = contextplay_plan::render::decode_unique(&record(path)?).map_err(|_| denied())?;
    let envelope: Envelope = serde_json::from_value(raw).map_err(|_| denied())?;
    let key = env::var(variable).map_err(|_| denied())?;
    let public = VerifyingKey::try_from(STANDARD.decode(key).map_err(|_| denied())?.as_slice())
        .map_err(|_| denied())?;
    if public.is_weak() {
        return Err(denied());
    }
    let signature =
        Signature::from_slice(&STANDARD.decode(envelope.signature).map_err(|_| denied())?)
            .map_err(|_| denied())?;
    let canonical = serde_json_canonicalizer::to_vec(&envelope.payload).map_err(|_| denied())?;
    public
        .verify_strict(&canonical, &signature)
        .map_err(|_| denied())?;
    Ok((
        serde_json::from_value(envelope.payload).map_err(|_| denied())?,
        format!("{:x}", Sha256::digest(canonical)),
        public,
    ))
}

fn identifier(s: &str) -> bool {
    (1..=64).contains(&s.len())
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
}

fn fingerprint(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}

fn tree(root: &Path, expected: &str) -> Result<BTreeMap<String, String>> {
    if root.is_symlink() {
        return Err(denied());
    }
    let mut files = BTreeMap::new();
    collect(root, root, &mut files)?;
    let bytes = serde_json_canonicalizer::to_vec(&files).map_err(|_| denied())?;
    if format!("{:x}", Sha256::digest(bytes)) != expected {
        return Err(denied());
    }
    Ok(files)
}

// Both signers match the component inventory against the pinned uv.lock.
// Rebuild the inventory by METADATA hash to detect missing or substituted rows.
fn components(site: &Path, files: &BTreeMap<String, String>, listed: &[Component]) -> Result<()> {
    let mut metadata = BTreeMap::new();
    for (path, hash) in files {
        if let Some(dir) = path.strip_suffix(".dist-info/METADATA")
            && !dir.contains('/')
            && metadata.insert(hash, path).is_some()
        {
            return Err(denied());
        }
    }
    if listed.is_empty() || listed.len() != metadata.len() {
        return Err(denied());
    }
    let mut previous = String::new();
    for component in listed {
        let path = metadata
            .remove(&component.metadata_sha256)
            .ok_or_else(denied)?;
        let name = component
            .name
            .split(['-', '_', '.'])
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("-")
            .to_ascii_lowercase();
        if name <= previous
            || component.name.len() > 64
            || !identifier(&name)
            || !component
                .name
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphanumeric)
            || !component
                .name
                .as_bytes()
                .last()
                .is_some_and(u8::is_ascii_alphanumeric)
            || !(1..=128).contains(&component.version.len())
            || !component
                .version
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b".+!_-".contains(&c))
        {
            return Err(denied());
        }
        previous = name;
        let data = record(&site.join(path))?;
        if format!("{:x}", Sha256::digest(&data)) != component.metadata_sha256 {
            return Err(denied());
        }
        let fields = data
            .split(|&c| c == b'\n')
            .take_while(|s| !s.is_empty() && *s != b"\r")
            .filter_map(|line| std::str::from_utf8(line).ok()?.split_once(':'))
            .filter(|(key, _)| {
                key.eq_ignore_ascii_case("name") || key.eq_ignore_ascii_case("version")
            });
        for (header, expected) in [("Name", &component.name), ("Version", &component.version)] {
            if fields
                .clone()
                .filter(|(key, _)| key.eq_ignore_ascii_case(header))
                .map(|(_, v)| v.trim())
                .ne([expected.as_str()])
            {
                return Err(denied());
            }
        }
    }
    Ok(())
}

fn evaluate(worker: &Worker, policy: &WorkerAdmission) -> Result<Trust> {
    let (build, id, builder) = signed::<Build>(
        worker.attestation.as_deref().ok_or_else(denied)?,
        worker.verify_key_env.as_deref().ok_or_else(denied)?,
    )?;
    let (review, approval, reviewer) = signed::<Review>(&policy.review, &policy.review_key_env)?;
    if builder == reviewer
        || build.format != "contextplay-worker-v2"
        || !identifier(&build.builder)
        || !fingerprint(&build.source_revision)
        || build.expires_at > (1 << 53) - 1
        || review.format != "contextplay-worker-review-v1"
        || review.build_sha256 != id
        || review.tier != "offline"
        || review.entries != ENTRIES
        || review.high != 0
        || review.critical != 0
        || review.scanner == build.builder
        || !identifier(&review.scanner)
        || review.scanned_at == 0
        || review.expires_at > build.expires_at
        || review.expires_at > review.scanned_at.saturating_add(7 * 86400)
        || build.interpreter != hash(&worker.executable)?
        || build.lock_sha256 != hash(&policy.lockfile)?
    {
        return Err(denied());
    }
    let package = tree(
        &worker.pythonpath.join("contextplay"),
        &build.package_sha256,
    )?;
    if ["__init__.py", "worker.py", "runtime/worker.py"]
        .iter()
        .any(|file| !package.contains_key(*file))
    {
        return Err(denied());
    }
    let site = tree(&policy.site_packages, &build.dependencies_sha256)?;
    components(&policy.site_packages, &site, &build.components)?;
    let revocations: Revocations =
        serde_yaml::from_slice(&record(&policy.revocations)?).map_err(|_| denied())?;
    let mut seen = BTreeSet::new();
    if revocations
        .revoked_builds
        .iter()
        .any(|s| !fingerprint(s) || *s == id || !seen.insert(s))
    {
        return Err(denied());
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| denied())?
        .as_secs();
    if review.scanned_at > now || now >= review.expires_at {
        return Err(denied());
    }
    Ok(Trust {
        digest: crate::core::digest(&(
            "worker-v2",
            &id,
            &approval,
            builder.to_bytes(),
            reviewer.to_bytes(),
        )),
        build_sha256: id,
        review_sha256: approval,
        tier: "offline",
        expires_at: review.expires_at,
    })
}

/// Bind the process to one build and review, including across study pages.
pub(crate) fn pin(worker: &mut Worker) -> Result<()> {
    let policy = worker.admission.as_ref().ok_or_else(denied)?;
    let verified = evaluate(worker, policy)?;
    worker.admission.as_mut().ok_or_else(denied)?.pinned = Some(verified);
    Ok(())
}

pub(crate) fn admitted(worker: &Worker) -> Result<Option<&Trust>> {
    let Some(policy) = &worker.admission else {
        return Ok(None);
    };
    let expected = policy.pinned.as_ref().ok_or_else(denied)?;
    if &evaluate(worker, policy)? != expected {
        return Err(denied());
    }
    policy
        .used
        .store(true, std::sync::atomic::Ordering::Release);
    Ok(Some(expected))
}
