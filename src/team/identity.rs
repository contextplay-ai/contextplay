//! Operator-pinned OAuth access-token verification for the team resource server.
use super::Access;
use anyhow::{Context, Result, ensure};
use base64::{
    Engine,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use ed25519_dalek::{Signature, VerifyingKey};
use serde::{
    Deserialize, Deserializer, Serialize,
    de::{self, MapAccess, Visitor},
};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeSet, HashMap, HashSet},
    fmt,
    fs::{self, File},
    io::Read,
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};
use tokio::io::AsyncReadExt;

const MAX_TOKEN_BYTES: usize = 8192;
const MAX_TRUST_BYTES: u64 = 1024 * 1024;
const MAX_SECONDS: u64 = 900;

/// Startup configuration and the location of the operator's live trust file.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Federation {
    pub(super) issuer: String,
    audience: String,
    trust: PathBuf,
    max_token_seconds: u64,
    pub(super) step_up_acr: String,
    pub(super) step_up_seconds: u64,
    browser: Option<Browser>,
    #[serde(skip)]
    release_verifier: [u8; 32],
}

/// Public OAuth client registration for interactive sign-in.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Browser {
    client_id: String,
    authorization_endpoint: String,
    token_endpoint: String,
    redirect_uri: String,
}

/// One preconfigured member identity, with its classification set by the operator.
#[derive(Clone, Debug, Deserialize, Serialize, Hash, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(super) struct Principal {
    pub(super) organization: String,
    pub(super) subject: String,
    pub(super) client_id: String,
    pub(super) kind: String,
}

/// Verified bearer metadata for live rechecks and encrypted job admission.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Session {
    issuer: String,
    audience: String,
    organization: String,
    subject: String,
    client_id: String,
    token_id: String,
    kid: String,
    fingerprint: [u8; 32],
    issued_at: u64,
    expires_at: u64,
    not_before: Option<u64>,
    acr: Option<String>,
    auth_time: Option<u64>,
}

impl Session {
    /// Match the three verified identity claims against an operator-provisioned member.
    pub(super) fn matches(&self, principal: &Principal) -> bool {
        self.organization == principal.organization
            && self.subject == principal.subject
            && self.client_id == principal.client_id
    }

    /// Return the access-token expiry in Unix seconds.
    pub(super) fn expires_at(&self) -> u64 {
        self.expires_at
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TrustDocument {
    keys: Vec<TrustKey>,
    #[serde(default)]
    disabled: Vec<DisabledSubject>,
    #[serde(default)]
    revoked_jti: Vec<String>,
    #[serde(default)]
    not_before: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TrustKey {
    kid: String,
    public_key: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DisabledSubject {
    organization: String,
    subject: String,
}

struct Trust {
    keys: HashMap<String, VerifyingKey>,
    disabled: HashMap<String, HashSet<String>>,
    revoked_jti: HashSet<String>,
    not_before: u64,
}

impl Trust {
    fn enabled(&self, organization: &str, subject: &str) -> bool {
        !self
            .disabled
            .get(organization)
            .is_some_and(|subjects| subjects.contains(subject))
    }

    fn permits(&self, session: &Session) -> bool {
        session.issued_at >= self.not_before
            && self.enabled(&session.organization, &session.subject)
            && !self.revoked_jti.contains(&session.token_id)
            && self.keys.get(&session.kid).is_some_and(|key| {
                let fingerprint: [u8; 32] = Sha256::digest(key.as_bytes()).into();
                fingerprint == session.fingerprint
            })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct JwtHeader {
    alg: String,
    typ: String,
    kid: String,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Audience {
    Single(String),
    Multiple(Vec<String>),
}

impl Audience {
    fn is_exclusive(&self, expected: &str) -> bool {
        match self {
            Self::Single(value) => value == expected,
            Self::Multiple(values) => values.as_slice() == [expected],
        }
    }
}

#[derive(Deserialize)]
struct Claims {
    iss: String,
    aud: Audience,
    sub: String,
    org_id: String,
    client_id: String,
    jti: String,
    iat: u64,
    exp: u64,
    project: String,
    scope: String,
    #[serde(default, deserialize_with = "optional_claim")]
    nbf: Option<u64>,
    #[serde(default, deserialize_with = "optional_claim")]
    acr: Option<String>,
    #[serde(default, deserialize_with = "optional_claim")]
    auth_time: Option<u64>,
}

fn optional_claim<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    T::deserialize(deserializer).map(Some)
}

/// Parse a JWT part as a JSON object with unique top-level names.
fn json_object(bytes: &[u8]) -> Option<Map<String, Value>> {
    struct UniqueObject;

    impl<'de> Visitor<'de> for UniqueObject {
        type Value = Map<String, Value>;

        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("a JSON object with unique names")
        }

        fn visit_map<M: MapAccess<'de>>(self, mut entries: M) -> Result<Self::Value, M::Error> {
            let mut values = Map::new();
            while let Some((name, value)) = entries.next_entry()? {
                if values.insert(name, value).is_some() {
                    return Err(de::Error::custom("duplicate JSON member"));
                }
            }
            Ok(values)
        }
    }

    let mut parser = serde_json::Deserializer::from_slice(bytes);
    let values = parser.deserialize_map(UniqueObject).ok()?;
    parser.end().ok()?;
    Some(values)
}

fn identifier(value: &str) -> bool {
    (1..=256).contains(&value.len()) && !value.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn assurance(value: &str) -> bool {
    (1..=256).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-._~:/@+".contains(&b))
}

fn oauth_url(value: &str) -> Option<reqwest::Url> {
    if value.len() > 2048
        || value
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || c == '\\')
    {
        return None;
    }
    let (scheme, rest) = value.split_once("://")?;
    let authority = rest.split('/').next()?;
    let url = reqwest::Url::parse(value).ok()?;
    if url.host_str().is_none()
        || authority.is_empty()
        || authority.contains('@')
        || url.port() == Some(0)
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return None;
    }
    if scheme == "https" {
        return Some(url);
    }
    let port = authority.strip_prefix("127.0.0.1:")?;
    (scheme == "http"
        && port.bytes().all(|b| b.is_ascii_digit())
        && port.parse::<u16>().is_ok_and(|p| p > 0))
    .then_some(url)
}

fn now_seconds() -> Option<u64> {
    Some(SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs())
}

impl Federation {
    /// Resolve the trusted operator path and validate the initial identity policy.
    pub(super) fn configure(&mut self, directory: &Path, release_verifier: [u8; 32]) -> Result<()> {
        ensure!(
            oauth_url(&self.issuer).is_some(),
            "Invalid federation issuer URL"
        );
        ensure!(identifier(&self.audience), "Invalid federation audience");
        ensure!(
            (1..=MAX_SECONDS).contains(&self.max_token_seconds)
                && (1..=MAX_SECONDS).contains(&self.step_up_seconds),
            "Federation lifetimes must be between 1 and {MAX_SECONDS} seconds"
        );
        ensure!(
            assurance(&self.step_up_acr),
            "Invalid federation step-up ACR"
        );
        if let Some(browser) = &self.browser {
            ensure!(
                identifier(&browser.client_id)
                    && oauth_url(&browser.authorization_endpoint).is_some()
                    && oauth_url(&browser.token_endpoint).is_some()
                    && oauth_url(&browser.redirect_uri)
                        .is_some_and(|url| url.path() == "/auth/callback"),
                "Invalid federation browser registration"
            );
        }
        ensure!(
            !self.trust.as_os_str().is_empty(),
            "Specify federation trust"
        );
        self.trust = directory.join(&self.trust);
        self.release_verifier = release_verifier;
        ensure!(
            fs::metadata(&self.trust)?.is_file(),
            "Use a regular federation trust file"
        );
        let file = File::open(&self.trust).context("Open federation trust file")?;
        ensure!(
            file.metadata()?.is_file(),
            "Use a regular federation trust file"
        );
        let mut bytes = Vec::new();
        file.take(MAX_TRUST_BYTES + 1).read_to_end(&mut bytes)?;
        self.parse_trust(&bytes)?;
        Ok(())
    }

    /// Validate member metadata before making it available to the team router.
    pub(super) fn validate(&self, principal: &Principal) -> Result<()> {
        ensure!(
            identifier(&principal.organization)
                && identifier(&principal.subject)
                && identifier(&principal.client_id)
                && matches!(principal.kind.as_str(), "human" | "workload"),
            "Invalid federation member identity"
        );
        Ok(())
    }

    /// Expose only public settings required by interactive clients.
    pub(super) fn public(&self) -> Value {
        json!({
            "issuer": self.issuer,
            "audience": self.audience,
            "step_up_acr": self.step_up_acr,
            "step_up_seconds": self.step_up_seconds,
            "browser": self.browser,
        })
    }

    /// Report whether this principal can open a session in the registered browser client.
    pub(super) fn browser_session(&self, principal: &Principal) -> bool {
        principal.kind == "human"
            && self
                .browser
                .as_ref()
                .is_some_and(|browser| browser.client_id == principal.client_id)
    }

    /// Verify the signed access token against the live operator trust and project.
    pub(super) async fn authenticate(&self, token: &str, project: &str) -> Option<Session> {
        if token.len() > MAX_TOKEN_BYTES {
            return None;
        }
        let (signed, signature) = token.rsplit_once('.')?;
        let (header, payload) = signed.split_once('.')?;
        let header: JwtHeader = serde_json::from_value(Value::Object(json_object(
            &URL_SAFE_NO_PAD.decode(header).ok()?,
        )?))
        .ok()?;
        if !matches!(header.alg.as_str(), "Ed25519" | "EdDSA")
            || !(header.typ.eq_ignore_ascii_case("at+jwt")
                || header.typ.eq_ignore_ascii_case("application/at+jwt"))
            || !identifier(&header.kid)
        {
            return None;
        }
        let signature = Signature::from_slice(&URL_SAFE_NO_PAD.decode(signature).ok()?).ok()?;
        let claims = json_object(&URL_SAFE_NO_PAD.decode(payload).ok()?)?;
        if claims.contains_key("cnf") {
            return None;
        }
        let claims: Claims = serde_json::from_value(Value::Object(claims)).ok()?;
        if claims.iss != self.issuer
            || !claims.aud.is_exclusive(&self.audience)
            || claims.project != project
            || claims.scope != "contextplay"
            || ![&claims.sub, &claims.org_id, &claims.client_id, &claims.jti]
                .into_iter()
                .all(|value| identifier(value))
            || claims.acr.as_deref().is_some_and(|value| !assurance(value))
            || claims
                .auth_time
                .is_some_and(|time| time == 0 || time > claims.iat)
        {
            return None;
        }
        let trust = self.load_trust().await?;
        let key = trust.keys.get(&header.kid)?;
        key.verify_strict(signed.as_bytes(), &signature).ok()?;
        let session = Session {
            issuer: claims.iss,
            audience: self.audience.clone(),
            organization: claims.org_id,
            subject: claims.sub,
            client_id: claims.client_id,
            token_id: claims.jti,
            kid: header.kid,
            fingerprint: Sha256::digest(key.as_bytes()).into(),
            issued_at: claims.iat,
            expires_at: claims.exp,
            not_before: claims.nbf,
            acr: claims.acr,
            auth_time: claims.auth_time,
        };
        (self.valid_at(&session, false, now_seconds()?) && trust.permits(&session))
            .then_some(session)
    }

    /// Recheck an admitted session against current time, identity policy, and assurance.
    pub(super) async fn current(&self, session: &Session, step_up: bool) -> bool {
        let Some(trust) = self.load_trust().await else {
            return false;
        };
        now_seconds().is_some_and(|now| self.valid_at(session, step_up, now))
            && trust.permits(session)
    }

    /// Resolve active human reviewers in this tenant and project using one policy read.
    pub(super) async fn reviewers(
        &self,
        members: &[Access],
        scope: &str,
    ) -> Option<BTreeSet<String>> {
        let trust = self.load_trust().await?;
        Some(
            members
                .iter()
                .filter(|member| {
                    member.scope == scope
                        && member.can("reviewer")
                        && member.identity.as_ref().is_some_and(|principal| {
                            principal.kind == "human"
                                && trust.enabled(&principal.organization, &principal.subject)
                        })
                })
                .map(|member| member.actor.clone())
                .collect(),
        )
    }

    /// Stable issuer and assurance policy for the governance pin.
    pub(super) fn governance_authority(&self) -> Result<Value> {
        Ok(json!([
            self.issuer,
            self.audience,
            self.max_token_seconds,
            self.step_up_acr,
            self.step_up_seconds,
            self.browser,
            super::governance::path_digest(&self.trust)?
        ]))
    }

    /// Resolve active human actors against a single snapshot of the live trust file.
    pub(super) async fn governance_humans(
        &self,
        members: &[Access],
        scope: &str,
    ) -> Option<BTreeSet<String>> {
        let trust = self.load_trust().await?;
        if trust.keys.is_empty() {
            return None;
        }
        Some(
            members
                .iter()
                .filter(|member| {
                    member.scope == scope
                        && member.identity.as_ref().is_some_and(|principal| {
                            principal.kind == "human"
                                && trust.enabled(&principal.organization, &principal.subject)
                        })
                })
                .map(|member| member.actor.clone())
                .collect(),
        )
    }

    /// Recheck token and assurance lifetimes synchronously after authorization waits.
    pub(super) fn valid_at(&self, session: &Session, step_up: bool, now: u64) -> bool {
        session.issuer == self.issuer
            && session.audience == self.audience
            && session.issued_at > 0
            && session.issued_at <= now
            && now < session.expires_at
            && session.expires_at - session.issued_at <= self.max_token_seconds
            && session.not_before.is_none_or(|time| time <= now)
            && (!step_up
                || (session.acr.as_deref() == Some(&self.step_up_acr)
                    && session.auth_time.is_some_and(|time| {
                        time > 0 && time <= session.issued_at && now - time <= self.step_up_seconds
                    })))
    }

    async fn load_trust(&self) -> Option<Trust> {
        if !tokio::fs::metadata(&self.trust).await.ok()?.is_file() {
            return None;
        }
        let file = tokio::fs::File::open(&self.trust).await.ok()?;
        if !file.metadata().await.ok()?.is_file() {
            return None;
        }
        let mut bytes = Vec::new();
        file.take(MAX_TRUST_BYTES + 1)
            .read_to_end(&mut bytes)
            .await
            .ok()?;
        self.parse_trust(&bytes).ok()
    }

    fn parse_trust(&self, bytes: &[u8]) -> Result<Trust> {
        ensure!(
            bytes.len() as u64 <= MAX_TRUST_BYTES,
            "Federation trust file exceeds 1 MiB"
        );
        let document: TrustDocument = serde_yaml::from_slice(bytes)
            .map_err(|_| anyhow::anyhow!("Invalid federation trust document"))?;
        let mut keys = HashMap::new();
        for entry in document.keys {
            ensure!(identifier(&entry.kid), "Invalid federation key ID");
            let raw: [u8; 32] = STANDARD
                .decode(&entry.public_key)
                .ok()
                .and_then(|value| value.try_into().ok())
                .context("Invalid federation Ed25519 public key encoding")?;
            let key =
                VerifyingKey::from_bytes(&raw).context("Invalid federation Ed25519 public key")?;
            ensure!(
                !key.is_weak() && raw != self.release_verifier,
                "Federation keys must be strong and separate from the release verifier"
            );
            ensure!(
                keys.insert(entry.kid, key).is_none(),
                "Duplicate federation key ID"
            );
        }
        let mut disabled = HashMap::<String, HashSet<String>>::new();
        for member in document.disabled {
            ensure!(
                identifier(&member.organization) && identifier(&member.subject),
                "Invalid federation offboarding identity"
            );
            ensure!(
                disabled
                    .entry(member.organization)
                    .or_default()
                    .insert(member.subject),
                "Duplicate federation offboarding identity"
            );
        }
        let mut revoked_jti = HashSet::new();
        for id in document.revoked_jti {
            ensure!(
                identifier(&id) && revoked_jti.insert(id),
                "Invalid or duplicate token revocation ID"
            );
        }
        Ok(Trust {
            keys,
            disabled,
            revoked_jti,
            not_before: document.not_before,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes_gcm::{Aes256Gcm, KeyInit};
    use ed25519_dalek::{Signer, SigningKey};
    use tempfile::TempDir;

    const ISSUER: &str = "https://issuer.example";
    const PROJECT: &str = "team-demo";
    const SETTINGS: &str = r#"
issuer: https://issuer.example
audience: contextplay
trust: identity.yaml
max_token_seconds: 300
step_up_acr: urn:example:mfa
step_up_seconds: 120
browser:
  client_id: browser-client
  authorization_endpoint: https://issuer.example/oauth/authorize
  token_endpoint: https://issuer.example/oauth/token
  redirect_uri: http://127.0.0.1:8000/auth/callback
"#;

    fn trust_document(key: &SigningKey) -> Value {
        json!({"keys": [{"kid": "key-1", "public_key": STANDARD.encode(key.verifying_key())}]})
    }

    fn install_trust(directory: &TempDir, document: &Value) {
        let bytes = serde_yaml::to_string(document).unwrap();
        let temporary = directory.path().join("identity.pending");
        fs::write(&temporary, bytes).unwrap();
        fs::rename(temporary, directory.path().join("identity.yaml")).unwrap();
    }

    fn configured() -> (TempDir, Federation, SigningKey) {
        let directory = tempfile::tempdir().unwrap();
        let key = SigningKey::from_bytes(&[7; 32]);
        install_trust(&directory, &trust_document(&key));
        let mut federation: Federation = serde_yaml::from_str(SETTINGS).unwrap();
        federation
            .configure(
                directory.path(),
                SigningKey::from_bytes(&[9; 32]).verifying_key().to_bytes(),
            )
            .unwrap();
        (directory, federation, key)
    }

    fn token_claims(now: u64) -> Value {
        json!({
            "iss": ISSUER,
            "aud": "contextplay",
            "sub": "principal-1",
            "org_id": "organization-1",
            "client_id": "browser-client",
            "jti": "token-1",
            "iat": now - 5,
            "exp": now + 60,
            "nbf": now - 10,
            "project": PROJECT,
            "scope": "contextplay",
            "acr": "urn:example:mfa",
            "auth_time": now - 10,
        })
    }

    fn signed(key: &SigningKey, header: &Value, claims: &str) -> String {
        let header = URL_SAFE_NO_PAD.encode(serde_json::to_vec(header).unwrap());
        let payload = URL_SAFE_NO_PAD.encode(claims);
        let signed = format!("{header}.{payload}");
        let signature = key.sign(signed.as_bytes());
        format!("{signed}.{}", URL_SAFE_NO_PAD.encode(signature.to_bytes()))
    }

    fn token(key: &SigningKey, claims: &Value) -> String {
        signed(
            key,
            &json!({"typ": "at+jwt", "alg": "Ed25519", "kid": "key-1"}),
            &claims.to_string(),
        )
    }

    #[tokio::test]
    async fn verifies_a_scoped_session_and_rechecks_assurance() {
        let (_directory, federation, key) = configured();
        let now = now_seconds().unwrap();
        let mut claims = token_claims(now);
        claims["aud"] = json!(["contextplay"]);
        claims["roles"] = json!(["publisher"]);
        let compact = signed(
            &key,
            &json!({"typ": "application/at+JWT", "alg": "EdDSA", "kid": "key-1"}),
            &claims.to_string(),
        );
        let session = federation.authenticate(&compact, PROJECT).await.unwrap();
        let mut member = Principal {
            organization: "organization-1".into(),
            subject: "principal-1".into(),
            client_id: "browser-client".into(),
            kind: "human".into(),
        };
        federation.validate(&member).unwrap();
        assert!(federation.browser_session(&member));
        assert_eq!(session.expires_at(), now + 60);
        assert!(session.matches(&member));
        member.organization = "organization-2".into();
        assert!(!session.matches(&member));
        member.kind = "workload".into();
        assert!(!federation.browser_session(&member));
        assert!(federation.current(&session, true).await);
        assert!(!federation.valid_at(&session, true, now + 60));
        assert!(!federation.valid_at(&session, false, now - 6));
        let sealed_body = serde_json::to_string(&session).unwrap();
        assert!(!sealed_body.contains(&compact));
        assert!(!sealed_body.contains("roles"));
        assert!(
            federation
                .current(&serde_json::from_str(&sealed_body).unwrap(), true)
                .await
        );

        claims["auth_time"] = json!(now - 121);
        let session = federation
            .authenticate(&token(&key, &claims), PROJECT)
            .await
            .unwrap();
        assert!(federation.current(&session, false).await);
        assert!(!federation.current(&session, true).await);
        claims["auth_time"] = json!(now - 10);
        claims["acr"] = json!("urn:example:other-acr");
        let session = federation
            .authenticate(&token(&key, &claims), PROJECT)
            .await
            .unwrap();
        assert!(!federation.current(&session, true).await);
    }

    #[tokio::test]
    async fn rejects_malformed_tokens_wrong_types_claims_and_signatures() {
        let (_directory, federation, key) = configured();
        let now = now_seconds().unwrap();
        let baseline = token_claims(now);
        for (field, value) in [
            ("iss", json!("https://another.example")),
            ("aud", json!("another")),
            ("aud", json!(["contextplay", "another"])),
            ("sub", json!("")),
            ("org_id", json!(" ")),
            ("client_id", json!(42)),
            ("jti", json!("")),
            ("scope", json!("contextplay publisher")),
            ("project", json!("another")),
            ("iat", json!(now + 1_000)),
            ("exp", json!(now)),
            ("exp", json!(now + 301)),
            ("nbf", json!(now + 1_000)),
            ("nbf", Value::Null),
            ("auth_time", json!(now)),
            ("cnf", json!({"jkt": "holder-key"})),
        ] {
            let mut claims = baseline.clone();
            claims[field] = value;
            assert!(
                federation
                    .authenticate(&token(&key, &claims), PROJECT)
                    .await
                    .is_none(),
                "accepted invalid {field}"
            );
        }
        for name in [
            "iss",
            "aud",
            "sub",
            "org_id",
            "client_id",
            "jti",
            "iat",
            "exp",
            "scope",
            "project",
        ] {
            let mut claims = baseline.clone();
            claims.as_object_mut().unwrap().remove(name);
            assert!(
                federation
                    .authenticate(&token(&key, &claims), PROJECT)
                    .await
                    .is_none()
            );
        }
        let wrong_signer = SigningKey::from_bytes(&[6; 32]);
        assert!(
            federation
                .authenticate(&token(&wrong_signer, &baseline), PROJECT)
                .await
                .is_none()
        );
        assert!(
            federation
                .authenticate(&token(&key, &baseline), "other-project")
                .await
                .is_none()
        );
        assert!(
            federation
                .authenticate(&"x".repeat(MAX_TOKEN_BYTES + 1), PROJECT)
                .await
                .is_none()
        );
        for header in [
            json!(["Ed25519", "at+jwt", "key-1"]),
            json!({"typ": "JWT", "alg": "Ed25519", "kid": "key-1"}),
            json!({"typ": "at+jwt", "alg": "none", "kid": "key-1"}),
            json!({"typ": "at+jwt", "alg": "HS256", "kid": "key-1"}),
            json!({"typ": "at+jwt", "alg": "Ed25519", "kid": "other-key"}),
            json!({"typ": "at+jwt", "alg": "Ed25519", "kid": "key-1", "jku": "https://another.example/keys"}),
        ] {
            let compact = signed(&key, &header, &baseline.to_string());
            assert!(federation.authenticate(&compact, PROJECT).await.is_none());
        }
        let mut duplicate = baseline.to_string();
        duplicate.pop();
        duplicate.push_str(",\"sub\":\"principal-1\"}");
        let compact = signed(
            &key,
            &json!({"typ": "at+jwt", "alg": "Ed25519", "kid": "key-1"}),
            &duplicate,
        );
        assert!(federation.authenticate(&compact, PROJECT).await.is_none());
    }

    #[tokio::test]
    async fn rereads_revocation_and_key_pins_for_existing_sessions() {
        let (directory, federation, key) = configured();
        let now = now_seconds().unwrap();
        let claims = token_claims(now);
        let compact = token(&key, &claims);
        let session = federation.authenticate(&compact, PROJECT).await.unwrap();
        let base = trust_document(&key);
        for (field, value) in [
            ("revoked_jti", json!(["token-1"])),
            (
                "disabled",
                json!([{"organization": "organization-1", "subject": "principal-1"}]),
            ),
            ("not_before", json!(now)),
            ("keys", json!([])),
            (
                "keys",
                trust_document(&SigningKey::from_bytes(&[8; 32]))["keys"].clone(),
            ),
            (
                "keys",
                trust_document(&SigningKey::from_bytes(&[9; 32]))["keys"].clone(),
            ),
        ] {
            let mut trust = base.clone();
            trust[field] = value;
            install_trust(&directory, &trust);
            assert!(
                federation.authenticate(&compact, PROJECT).await.is_none(),
                "{field}"
            );
            assert!(!federation.current(&session, false).await, "{field}");
        }
        let path = directory.path().join("identity.yaml");
        fs::remove_file(&path).unwrap();
        assert!(!federation.current(&session, false).await);
        for invalid in [
            vec![b' '; MAX_TRUST_BYTES as usize + 1],
            b"keys: invalid\n".to_vec(),
        ] {
            fs::write(&path, invalid).unwrap();
            assert!(!federation.current(&session, false).await);
        }
        install_trust(&directory, &base);
        assert!(federation.current(&session, false).await);
        let mut trust = base;
        trust["disabled"] = json!([{"organization": "organization-2", "subject": "principal-1"}]);
        install_trust(&directory, &trust);
        assert!(federation.current(&session, false).await);
    }

    #[tokio::test]
    async fn governance_authorities_follow_live_human_membership() {
        let (directory, federation, key) = configured();
        let member = |actor: &str, kind: &str, scope: &str| Access {
            tenant: "tenant".into(),
            scope: scope.into(),
            actor: actor.into(),
            roles: vec!["publisher".into()],
            owns_bindings: Vec::new(),
            token: None,
            identity: Some(Principal {
                organization: "organization-1".into(),
                subject: actor.into(),
                client_id: "browser-client".into(),
                kind: kind.into(),
            }),
            session: None,
            cipher: Aes256Gcm::new_from_slice(&[2; 32]).unwrap(),
        };
        let members = [
            member("human-1", "human", "scope"),
            member("workload-1", "workload", "scope"),
            member("human-2", "human", "other-scope"),
        ];
        assert_eq!(
            federation.governance_humans(&members, "scope").await,
            Some(BTreeSet::from(["human-1".into()]))
        );
        let mut policy = trust_document(&key);
        policy["disabled"] = json!([{"organization":"organization-1","subject":"human-1"}]);
        install_trust(&directory, &policy);
        assert_eq!(
            federation.governance_humans(&members, "scope").await,
            Some(BTreeSet::new())
        );
        policy["keys"] = json!([]);
        install_trust(&directory, &policy);
        assert_eq!(federation.governance_humans(&members, "scope").await, None);
    }

    #[test]
    fn validates_startup_settings_and_exposes_only_public_metadata() {
        let (directory, federation, key) = configured();
        assert_eq!(
            federation.public(),
            json!({
                "issuer": ISSUER, "audience": "contextplay",
                "step_up_acr": "urn:example:mfa", "step_up_seconds": 120,
                "browser": {
                    "client_id": "browser-client",
                    "authorization_endpoint": "https://issuer.example/oauth/authorize",
                    "token_endpoint": "https://issuer.example/oauth/token",
                    "redirect_uri": "http://127.0.0.1:8000/auth/callback"
                }
            })
        );
        assert!(oauth_url("http://127.0.0.1:8080/issuer/path").is_some());
        for uri in [
            "http://localhost:8000/auth/callback",
            "http://127.0.0.1:/auth/callback",
            "https://user@issuer.example/oauth/token",
            "https://@issuer.example/oauth/token",
            "https://issuer.example/oauth/token?query=secret",
            "https://issuer.example/oauth/token#fragment",
            "https:///issuer.example/oauth/token",
        ] {
            assert!(oauth_url(uri).is_none(), "{uri}");
        }
        for bad in [
            SETTINGS.replace("300", "901"),
            SETTINGS.replace("urn:example:mfa", "'acr\"bad'"),
            SETTINGS.replace("/auth/callback", "/other-callback"),
        ] {
            let mut settings: Federation = serde_yaml::from_str(&bad).unwrap();
            assert!(
                settings
                    .configure(directory.path(), federation.release_verifier)
                    .is_err()
            );
        }
        let mut duplicate = trust_document(&key);
        let entry = duplicate["keys"][0].clone();
        duplicate["keys"].as_array_mut().unwrap().push(entry);
        install_trust(&directory, &duplicate);
        let mut settings: Federation = serde_yaml::from_str(SETTINGS).unwrap();
        assert!(
            settings
                .configure(directory.path(), federation.release_verifier)
                .is_err()
        );
    }
}
