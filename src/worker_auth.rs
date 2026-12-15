//! Optional operator attestations for locally installed ContextPlay workers.
mod launch;
mod supply;
use crate::{Error, Result, core::Worker};
use base64::{Engine, engine::general_purpose::STANDARD};
use ed25519_dalek::{Signature, VerifyingKey};
pub(crate) use launch::{run, scratch};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    env, fs,
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};
pub(crate) use supply::{Trust, admitted, pin};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    signature: String,
    payload: serde_json::Value,
}

fn denied() -> Error {
    Error::new(
        "WORKER_UNTRUSTED",
        "The installed worker is missing a valid, current build attestation",
    )
}

fn collect(root: &Path, dir: &Path, files: &mut BTreeMap<String, String>) -> Result<()> {
    for entry in fs::read_dir(dir).map_err(|_| denied())? {
        let entry = entry.map_err(|_| denied())?;
        let path = entry.path();
        let kind = entry.file_type().map_err(|_| denied())?;
        if kind.is_symlink() {
            return Err(denied());
        }
        if kind.is_dir() {
            if entry.file_name() != "__pycache__" {
                collect(root, &path, files)?;
            }
        } else if kind.is_file() {
            let name = path
                .strip_prefix(root)
                .map_err(|_| denied())?
                .to_str()
                .ok_or_else(denied)?;
            files.insert(name.replace(std::path::MAIN_SEPARATOR, "/"), hash(&path)?);
        } else {
            return Err(denied());
        }
    }
    Ok(())
}

fn hash(path: &Path) -> Result<String> {
    if !path.is_file() {
        return Err(denied());
    }
    let mut file = fs::File::open(path).map_err(|_| denied())?;
    let mut hash = Sha256::new();
    std::io::copy(&mut file, &mut hash).map_err(|_| denied())?;
    Ok(format!("{:x}", hash.finalize()))
}

pub(crate) fn verify(worker: &Worker) -> Result<()> {
    if admitted(worker)?.is_some() {
        return Ok(());
    }
    let Some(path) = &worker.attestation else {
        return if worker.verify_key_env.is_none() {
            Ok(())
        } else {
            Err(denied())
        };
    };
    let key = env::var(worker.verify_key_env.as_ref().ok_or_else(denied)?).map_err(|_| denied())?;
    let bytes: [u8; 32] = STANDARD
        .decode(key)
        .map_err(|_| denied())?
        .try_into()
        .map_err(|_| denied())?;
    let public = VerifyingKey::from_bytes(&bytes).map_err(|_| denied())?;
    let seal: Envelope =
        serde_json::from_slice(&fs::read(path).map_err(|_| denied())?).map_err(|_| denied())?;
    let sig = Signature::from_slice(&STANDARD.decode(seal.signature).map_err(|_| denied())?)
        .map_err(|_| denied())?;
    public
        .verify_strict(
            &serde_json_canonicalizer::to_vec(&seal.payload).map_err(|_| denied())?,
            &sig,
        )
        .map_err(|_| denied())?;
    let current = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| denied())?
        .as_secs();
    let root = worker.pythonpath.join("contextplay");
    if root.is_symlink()
        || seal.payload["format"] != "contextplay-worker-v1"
        || seal.payload["expires_at"].as_u64().unwrap_or_default() <= current
        || seal.payload["interpreter"] != hash(&worker.executable)?
    {
        return Err(denied());
    }
    let mut files = BTreeMap::new();
    collect(&root, &root, &mut files)?;
    if seal.payload["files"] != serde_json::json!(files) || !files.contains_key("runtime/worker.py")
    {
        return Err(denied());
    }
    Ok(())
}

pub(crate) enum Entry {
    Slides,
    Registered,
}

const ENTRIES: [&str; 2] = ["contextplay.worker", "contextplay.runtime.worker"];

// This source participates in the registered planner fingerprint. Keep limits
// below a host's existing ceilings and activate them before workload imports.
const BOOTSTRAP: &str = r#"
import resource, sys

cpu_seconds, entry, *sealed_paths = sys.argv[1:]

def cap(which, ceiling):
    soft, hard = resource.getrlimit(which)
    soft = ceiling if soft == resource.RLIM_INFINITY else min(soft, ceiling)
    hard = ceiling if hard == resource.RLIM_INFINITY else min(hard, ceiling)
    resource.setrlimit(which, (soft, hard))

cap(resource.RLIMIT_CPU, int(cpu_seconds))
cap(resource.RLIMIT_NOFILE, 128)
cap(resource.RLIMIT_FSIZE, 32 * 1024**2)
cap(resource.RLIMIT_CORE, 0)
if sys.platform.startswith("linux"):
    cap(resource.RLIMIT_AS, 4 * 1024**3)

import runpy

if sealed_paths:
    import importlib.util, os
    package, site = sealed_paths
    sys.path.append(site)
    spec = importlib.util.spec_from_file_location(
        "contextplay", os.path.join(package, "__init__.py"), submodule_search_locations=[package]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["contextplay"] = module
    spec.loader.exec_module(module)

sys.argv = [entry]
runpy.run_module(entry, run_name="__main__", alter_sys=True)
"#;

/// Start only a server-selected module. In v2 no site hooks, unmeasured package
/// siblings or existing bytecode caches participate in interpreter startup.
pub(crate) fn configure(
    worker: &Worker,
    command: &mut std::process::Command,
    scratch: &Path,
    entry: Entry,
) {
    let module = ENTRIES[entry as usize];
    command
        .current_dir(scratch)
        .env("HOME", scratch)
        .env("TMPDIR", scratch)
        .env("XDG_CACHE_HOME", scratch);
    if worker.admission.is_some() {
        command.args(["-I", "-S", "-B", "-X", "pycache_prefix=cache"]);
    } else {
        if worker.attestation.is_some() {
            command.env("PYTHONPYCACHEPREFIX", scratch.join("cache"));
        }
        command
            .args(["-B", "-P", "-s"])
            .env("PYTHONPATH", &worker.pythonpath);
    }

    command
        .args(["-c", BOOTSTRAP])
        .arg(
            worker
                .timeout_ms
                .div_ceil(1000)
                .saturating_add(1)
                .to_string(),
        )
        .arg(module);
    if let Some(policy) = &worker.admission {
        command
            .arg(worker.pythonpath.join("contextplay"))
            .arg(&policy.site_packages);
    }
}
