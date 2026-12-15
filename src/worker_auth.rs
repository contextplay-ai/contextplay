//! Optional operator attestations for locally installed ContextPlay workers.
mod supply;
use crate::{Error, Result, core::Worker};
use base64::{Engine, engine::general_purpose::STANDARD};
use ed25519_dalek::{Signature, VerifyingKey};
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

/// Start only a server-selected module. In v2 no site hooks, unmeasured package
/// siblings or existing bytecode caches participate in interpreter startup.
pub(crate) fn configure(
    worker: &Worker,
    command: &mut std::process::Command,
    scratch: &Path,
    entry: Entry,
) {
    let module = ENTRIES[entry as usize];
    command.current_dir(scratch);
    if let Some(policy) = &worker.admission {
        command
            .args([
                "-I",
                "-S",
                "-B",
                "-X",
                "pycache_prefix=cache",
                "-c",
                r#"
import importlib.util, os, runpy, sys
package, site, entry = sys.argv[1:]
sys.path.append(site)
spec = importlib.util.spec_from_file_location("contextplay", os.path.join(package, "__init__.py"),
                                             submodule_search_locations=[package])
module = importlib.util.module_from_spec(spec)
sys.modules["contextplay"] = module
spec.loader.exec_module(module)
sys.argv = [entry]
runpy.run_module(entry, run_name="__main__", alter_sys=True)
"#,
            ])
            .arg(worker.pythonpath.join("contextplay"))
            .arg(&policy.site_packages)
            .arg(module);
    } else {
        if worker.attestation.is_some() {
            command.env("PYTHONPYCACHEPREFIX", scratch.join("cache"));
        }
        command
            .args(["-B", "-P", "-s", "-m", module])
            .env("PYTHONPATH", &worker.pythonpath);
    }
}
