//! Snapshot-only buffer reuse for the existing AES-GCM envelope.

use super::{Access, Result, anyhow, ensure};
use aes_gcm::{Aes256Gcm, Nonce, Tag, aead::AeadInOut};
use std::{fs::File, io::Read, path::Path};

const NONCE_BYTES: usize = 12;
const TAG_BYTES: usize = 16;
const OVERHEAD: usize = NONCE_BYTES + TAG_BYTES;

fn sealed_size(plaintext_bytes: usize) -> Result<usize> {
    plaintext_bytes
        .checked_add(OVERHEAD)
        .ok_or_else(|| anyhow!("snapshot exceeds addressable size"))
}

// Reserve in stable size classes as a project grows. A buffer never
// crosses requests, and only the actual bytes contribute to quota.
fn buffer(size: usize) -> Result<Vec<u8>> {
    let unit = if size < 1024 * 1024 {
        64 * 1024
    } else {
        1024 * 1024
    };
    let capacity = size
        .checked_next_multiple_of(unit)
        .ok_or_else(|| anyhow!("snapshot exceeds addressable size"))?;
    let mut bytes = Vec::new();
    bytes.try_reserve_exact(capacity)?;
    Ok(bytes)
}

/// Read the immutable object into an owned, size-classed envelope buffer.
pub(super) async fn read(path: std::path::PathBuf) -> Result<Vec<u8>> {
    tokio::task::spawn_blocking(move || {
        let file = File::open(path)?;
        let size = usize::try_from(file.metadata()?.len())?;
        let mut bytes = buffer(size)?;
        file.take(size as u64 + 1).read_to_end(&mut bytes)?;
        ensure!(bytes.len() == size, "snapshot length changed");
        Ok(bytes)
    })
    .await?
}

/// Authenticate an existing snapshot and return its plaintext in the original buffer.
pub(super) fn open(access: &Access, purpose: &str, mut bytes: Vec<u8>) -> Result<Vec<u8>> {
    ensure!(bytes.len() >= OVERHEAD, "truncated artifact");
    let end = bytes.len() - TAG_BYTES;
    let (nonce, rest) = bytes.split_at_mut(NONCE_BYTES);
    let (ciphertext, tag) = rest.split_at_mut(end - NONCE_BYTES);
    let aad = format!("{}:{purpose}", access.scope);
    access
        .cipher
        .decrypt_inout_detached(
            <&Nonce<_>>::try_from(&*nonce).map_err(|_| anyhow!("invalid artifact"))?,
            aad.as_bytes(),
            ciphertext.into(),
            <&Tag>::try_from(&*tag).map_err(|_| anyhow!("invalid artifact"))?,
        )
        .map_err(|_| anyhow!("invalid artifact"))?;
    bytes.copy_within(NONCE_BYTES..end, 0);
    bytes.truncate(end - NONCE_BYTES);
    Ok(bytes)
}

fn seal(cipher: &Aes256Gcm, aad: &str, mut file: File) -> Result<Vec<u8>> {
    let size = sealed_size(usize::try_from(file.metadata()?.len())?)?;
    let mut bytes = buffer(size)?;
    bytes.resize(NONCE_BYTES, 0);
    file.read_to_end(&mut bytes)?;

    let mut nonce = Nonce::default();
    getrandom::fill(&mut nonce).map_err(|_| anyhow!("Nonce generation failed"))?;
    let tag = cipher
        .encrypt_inout_detached(&nonce, aad.as_bytes(), (&mut bytes[NONCE_BYTES..]).into())
        .map_err(|_| anyhow!("sealing failed"))?;
    bytes[..NONCE_BYTES].copy_from_slice(&nonce);
    bytes.extend_from_slice(&tag);
    Ok(bytes)
}

/// Load a completed SQLite file into its final envelope buffer and encrypt it in place.
pub(super) async fn seal_file(access: &Access, purpose: &str, path: &Path) -> Result<Vec<u8>> {
    let cipher = access.cipher.clone();
    let aad = format!("{}:{purpose}", access.scope);
    let path = path.to_owned();
    tokio::task::spawn_blocking(move || seal(&cipher, &aad, File::open(path)?)).await?
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes_gcm::KeyInit;
    use std::fs;

    fn access(scope: &str) -> Access {
        Access {
            tenant: "tenant".into(),
            scope: scope.into(),
            actor: "actor".into(),
            roles: vec![],
            owns_bindings: vec![],
            token: None,
            identity: None,
            session: None,
            cipher: Aes256Gcm::new_from_slice(&[1; 32]).unwrap(),
        }
    }

    #[tokio::test]
    async fn snapshot_buffer_is_compatible_in_both_directions() {
        let actor = access("scope");
        let scratch = tempfile::tempdir().unwrap();
        let path = scratch.path().join("state.sqlite3");
        for len in [0, 1, 4096, 65536] {
            let payload: Vec<_> = (0..len).map(|n| (n % 251) as u8).collect();
            let legacy = actor.seal("object", &payload).unwrap();
            let allocation = legacy.as_ptr();
            let plaintext = open(&actor, "object", legacy).unwrap();
            assert_eq!(plaintext, payload);
            assert_eq!(plaintext.as_ptr(), allocation);

            fs::write(&path, &payload).unwrap();
            let optimized = seal_file(&actor, "object", &path).await.unwrap();
            assert_eq!(optimized.len(), len + 28);
            assert_eq!(actor.open("object", &optimized).unwrap(), payload);
            assert_eq!(open(&actor, "object", optimized).unwrap(), payload);
        }
    }

    #[test]
    fn snapshot_buffer_rejects_tampering_and_truncation() {
        let actor = access("scope");
        let legacy = actor.seal("object", b"sqlite data").unwrap();
        for changed_byte in [0, NONCE_BYTES, legacy.len() - 1] {
            let mut corrupted = legacy.clone();
            corrupted[changed_byte] ^= 1;
            assert!(open(&actor, "object", corrupted).is_err());
        }
        assert!(open(&actor, "other-object", legacy.clone()).is_err());
        assert!(open(&access("other-scope"), "object", legacy.clone()).is_err());
        for len in [0, NONCE_BYTES, OVERHEAD - 1, legacy.len() - 1] {
            assert!(open(&actor, "object", legacy[..len].to_vec()).is_err());
        }
    }

    #[tokio::test]
    async fn snapshot_buffer_capacity_is_never_persisted() {
        let actor = access("scope");
        let scratch = tempfile::tempdir().unwrap();
        let path = scratch.path().join("state.sqlite3");
        for size in [65535, 65536, 65537, 1048575, 1048576, 1048577] {
            let payload = vec![98; size - OVERHEAD];
            fs::write(&path, &payload).unwrap();
            let sealed = seal_file(&actor, "object", &path).await.unwrap();
            assert_eq!(sealed.len(), size);
            fs::write(&path, &sealed).unwrap();
            let loaded = read(path.clone()).await.unwrap();
            assert_eq!(loaded.len(), size);
            assert_eq!(loaded, sealed);
            assert_eq!(open(&actor, "object", loaded).unwrap(), payload);
        }
        assert!(buffer(usize::MAX).is_err());
    }

    #[test]
    fn snapshot_buffer_checks_exact_envelope_size() {
        assert_eq!(sealed_size(0).unwrap(), 28);
        assert_eq!(sealed_size(4096).unwrap(), 4124);
        assert_eq!(sealed_size(usize::MAX - 28).unwrap(), usize::MAX);
        assert!(sealed_size(usize::MAX - 27).is_err());
    }
}
