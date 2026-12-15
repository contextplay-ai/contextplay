//! Each run gets an independent random key in its private workflow snapshot.
use super::*;
use aes_gcm::{
    Aes256Gcm, KeyInit, Nonce,
    aead::{Aead, AeadCore, OsRng, Payload},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};

pub(super) fn key() -> [u8; 32] {
    Aes256Gcm::generate_key(OsRng).into()
}

pub(super) fn seal(key: &[u8; 32], water: u64, offset: u64, aad: &[u8]) -> Result<String> {
    let nonce = Aes256Gcm::generate_nonce(&mut OsRng);
    let bytes = [water.to_be_bytes(), offset.to_be_bytes()].concat();
    let sealed = Aes256Gcm::new(key.into())
        .encrypt(
            &nonce,
            Payload {
                msg: bytes.as_slice(),
                aad,
            },
        )
        .map_err(|_| Error::new("STORAGE_ERROR", "Cannot create trace cursor"))?;
    Ok(B64.encode([nonce.as_slice(), &sealed].concat()))
}

pub(super) fn open(key: &[u8; 32], token: &str, aad: &[u8]) -> Result<(u64, u64)> {
    let bad = || invalid("Invalid trace cursor");
    if token.len() != 59 {
        return Err(bad());
    }
    let bytes = B64.decode(token).map_err(|_| bad())?;
    let (nonce, ciphertext) = bytes.split_at(12);
    let plain = Aes256Gcm::new(key.into())
        .decrypt(
            Nonce::from_slice(nonce),
            Payload {
                msg: ciphertext,
                aad,
            },
        )
        .map_err(|_| bad())?;
    let (water, offset) = plain.split_at(8);
    Ok((
        u64::from_be_bytes(water.try_into().map_err(|_| bad())?),
        u64::from_be_bytes(offset.try_into().map_err(|_| bad())?),
    ))
}
