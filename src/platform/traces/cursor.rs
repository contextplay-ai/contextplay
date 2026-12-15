//! Each run gets an independent random key in its private workflow snapshot.
use super::*;
use aes_gcm::{
    Aes256Gcm, KeyInit, Nonce,
    aead::{Aead, Payload},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};

pub(super) fn key() -> Result<[u8; 32]> {
    let mut key = [0; 32];
    getrandom::fill(&mut key)
        .map_err(|_| Error::new("STORAGE_ERROR", "Cannot create trace cursor key"))?;
    Ok(key)
}

pub(super) fn seal(key: &[u8; 32], water: u64, offset: u64, aad: &[u8]) -> Result<String> {
    let mut nonce = Nonce::default();
    getrandom::fill(&mut nonce)
        .map_err(|_| Error::new("STORAGE_ERROR", "Cannot create trace cursor"))?;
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
            <&Nonce<_>>::try_from(nonce).map_err(|_| bad())?,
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_existing_cursor_format() {
        let key = [1; 32];
        let token = "AAECAwQFBgcICQoLu6aVJiD-Bn3-aufEIGnIqnHSfaf5ojr5eYFPnTj1HLY";
        assert_eq!(open(&key, token, b"scope").unwrap(), (4, 9));
        assert!(open(&key, token, b"other-scope").is_err());
    }
}
