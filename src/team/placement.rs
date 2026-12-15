//! Signed, fenced placement of team scopes within one PostgreSQL authority.

use super::*;
use ed25519_dalek::{Signature, VerifyingKey};
use std::collections::BTreeSet;
use tokio::io::AsyncReadExt;
use tokio_postgres::GenericClient;

const DOMAIN: &[u8] = b"contextplay.placement.v1\0";
const MAX_LEASE_SECONDS: i64 = 86_400;
const MAX_SAFE_INTEGER: i64 = 9_007_199_254_740_991;
const MAX_PAYLOAD: usize = 65_536;
const MAX_FILE: u64 = 1_048_576;
const MAX_ROUTES: usize = 1024;
const HISTORY_PAGE: i64 = 128;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Policy {
    pub(super) cell: String,
    pub(super) public_key: String,
    pub(super) authority: String,
    pub(super) routes: PathBuf,
}

impl Policy {
    /// Validate trusted settings and keep placement keys separate from release signing keys.
    pub(super) fn validate(&self, region: &str, signing_verifier: [u8; 32]) -> Result<()> {
        ensure!(
            label(&self.cell) && label(&self.authority) && label(region),
            "Placement requires valid operator cell, authority and region"
        );
        ensure!(
            !self.routes.as_os_str().is_empty() && self.routes.is_relative(),
            "Placement routes must be relative to the team settings"
        );
        ensure!(
            self.key()?.to_bytes() != signing_verifier,
            "Use an independent placement verification key"
        );
        Ok(())
    }

    fn key(&self) -> Result<VerifyingKey> {
        verification_key(&self.public_key)
    }
}

fn label(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
}

fn scope_for(tenant: &str, project: &str) -> String {
    json!([tenant, project]).to_string()
}

fn decode(value: &str, max: usize) -> Result<Vec<u8>> {
    ensure!(
        value.len() <= max.div_ceil(3) * 4,
        "Placement value exceeds its encoded size limit"
    );
    let raw = STANDARD.decode(value).context("Invalid placement Base64")?;
    ensure!(
        raw.len() <= max && STANDARD.encode(&raw) == value,
        "Invalid placement Base64"
    );
    Ok(raw)
}

fn verification_key(value: &str) -> Result<VerifyingKey> {
    let raw: [u8; 32] = decode(value, 32)?
        .try_into()
        .map_err(|_| anyhow!("Invalid placement verification key length"))?;
    let key = VerifyingKey::from_bytes(&raw).context("Invalid placement verification key")?;
    ensure!(!key.is_weak(), "Weak placement verification key");
    Ok(key)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum RouteState {
    Active,
    Frozen,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Claims {
    format: u8,
    authority: String,
    tenant: String,
    project: String,
    region: String,
    cell: String,
    legal_regions: Vec<String>,
    epoch: i64,
    state: RouteState,
    // A value requires an explicit field even when its JSON value is null.
    previous_sha256: Value,
    issued_at: i64,
    expires_at: i64,
}

impl Claims {
    fn validate(&self) -> Result<()> {
        ensure!(
            self.format == 1
                && label(&self.authority)
                && label(&self.cell)
                && label(&self.region)
                && (1..=256).contains(&self.tenant.len())
                && (1..=256).contains(&self.project.len())
                && !self.tenant.chars().any(char::is_control)
                && !self.project.chars().any(char::is_control)
                && (1..=MAX_SAFE_INTEGER).contains(&self.epoch)
                && (1..=MAX_SAFE_INTEGER).contains(&self.issued_at)
                && (self.issued_at..=MAX_SAFE_INTEGER).contains(&self.expires_at)
                && (1..=MAX_LEASE_SECONDS).contains(&(self.expires_at - self.issued_at)),
            "Invalid signed placement claims"
        );
        let mut legal = BTreeSet::new();
        ensure!(
            (1..=64).contains(&self.legal_regions.len())
                && self
                    .legal_regions
                    .iter()
                    .all(|r| label(r) && legal.insert(r))
                && legal.contains(&self.region),
            "Placement region must be in the unique legal regions list"
        );
        let previous = self.previous_sha256.as_str();
        let valid_hash = previous.is_some_and(|digest| {
            digest.len() == 64
                && digest
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        });
        ensure!(
            (self.epoch == 1 && self.previous_sha256.is_null() && self.state == RouteState::Active)
                || (self.epoch > 1 && valid_hash),
            "Invalid placement parent or first epoch"
        );
        Ok(())
    }

    fn current(&self, now: i64) -> bool {
        self.issued_at <= now && now < self.expires_at
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    payload: String,
    signature: String,
}

struct Signed {
    payload: Vec<u8>,
    signature: Vec<u8>,
    claims: Claims,
    sha256: String,
}

impl Signed {
    fn verify(payload: Vec<u8>, signature: Vec<u8>, key: &VerifyingKey) -> Result<Self> {
        ensure!(
            (1..=MAX_PAYLOAD).contains(&payload.len()),
            "Placement payload exceeds its size limit"
        );
        let detached =
            Signature::from_slice(&signature).context("Invalid placement signature length")?;
        let mut message = Vec::with_capacity(DOMAIN.len() + payload.len());
        message.extend_from_slice(DOMAIN);
        message.extend_from_slice(&payload);
        key.verify_strict(&message, &detached)
            .context("Invalid placement signature")?;
        let claims: Claims =
            serde_json::from_slice(&payload).context("Invalid placement payload")?;
        claims.validate()?;
        let sha256 = format!("{:x}", Sha256::digest(&payload));
        Ok(Self {
            payload,
            signature,
            claims,
            sha256,
        })
    }

    fn decode(envelope: Envelope, key: &VerifyingKey) -> Result<Self> {
        Self::verify(
            decode(&envelope.payload, MAX_PAYLOAD)?,
            decode(&envelope.signature, 64)?,
            key,
        )
    }
}

fn transition(current: Option<&Signed>, next: &Signed) -> Result<bool> {
    let Some(current) = current else {
        ensure!(
            next.claims.epoch == 1,
            "First placement must be active at epoch 1"
        );
        return Ok(true);
    };
    if next.sha256 == current.sha256 {
        ensure!(
            next.payload == current.payload && next.signature == current.signature,
            "Placement replay must match the stored envelope"
        );
        return Ok(false);
    }
    let old = &current.claims;
    let new = &next.claims;
    ensure!(
        old.epoch.checked_add(1) == Some(new.epoch)
            && new.previous_sha256.as_str() == Some(current.sha256.as_str())
            && (
                old.authority.as_str(),
                old.tenant.as_str(),
                old.project.as_str(),
                old.region.as_str()
            ) == (
                new.authority.as_str(),
                new.tenant.as_str(),
                new.project.as_str(),
                new.region.as_str()
            ),
        "Placement must link the next epoch within its pinned authority and region"
    );
    ensure!(
        match (old.state, new.state) {
            (RouteState::Active, RouteState::Active | RouteState::Frozen) => old.cell == new.cell,
            (RouteState::Frozen, RouteState::Active) => true,
            (RouteState::Frozen, RouteState::Frozen) => false,
        },
        "Placement owner changes require a frozen predecessor"
    );
    Ok(true)
}

async fn now(db: &impl GenericClient) -> Result<i64> {
    Ok(db
        .query_one(
            "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint",
            &[],
        )
        .await?
        .get(0))
}

async fn stored(
    db: &impl GenericClient,
    scope: &str,
    policy: Option<&Policy>,
) -> Result<Option<Signed>> {
    let row = db.query_one(
        "SELECT a.authority,a.public_key,a.epoch,a.payload_sha256,a.tenant,a.project,a.region,
            h.payload_sha256,h.payload,h.signature,previous.payload_sha256,
            previous.payload,previous.signature,latest.epoch
         FROM (SELECT $1::text AS scope) requested
         LEFT JOIN cp_placement_anchors a USING(scope)
         LEFT JOIN cp_placement_history h ON h.scope=a.scope AND h.epoch=a.epoch
         LEFT JOIN cp_placement_history previous ON previous.scope=a.scope AND previous.epoch=a.epoch-1
         LEFT JOIN LATERAL (SELECT epoch FROM cp_placement_history
                WHERE scope=requested.scope ORDER BY epoch DESC LIMIT 1) latest ON true",
        &[&scope],
    ).await?;
    let epoch: Option<i64> = row.get(2);
    let latest: Option<i64> = row.get(13);
    ensure!(
        consistent_anchor(epoch, latest),
        "Placement anchor does not match the latest signed history"
    );
    let Some(epoch) = epoch else {
        return Ok(None);
    };
    let policy = policy.context("Placement settings are required for an enrolled scope")?;
    let key = policy.key()?;
    ensure!(
        row.get::<_, &str>(0) == policy.authority && row.get::<_, &[u8]>(1) == key.as_bytes(),
        "Placement authority or key differs from the enrolled binding"
    );
    let raw = row
        .get::<_, Option<Vec<u8>>>(8)
        .context("Missing signed placement history")?;
    let detached = row
        .get::<_, Option<Vec<u8>>>(9)
        .context("Missing signed placement history")?;
    let current = Signed::verify(raw, detached, &key)?;
    let claims = &current.claims;
    let previous: Option<&str> = row.get(10);
    ensure!(
        epoch == claims.epoch
            && row.get::<_, &str>(3) == current.sha256
            && row.get::<_, Option<&str>>(7) == Some(current.sha256.as_str())
            && claims.tenant == row.get::<_, &str>(4)
            && claims.project == row.get::<_, &str>(5)
            && claims.region == row.get::<_, &str>(6)
            && claims.authority == policy.authority
            && scope_for(&claims.tenant, &claims.project) == scope
            && claims.previous_sha256.as_str() == previous,
        "Stored placement does not match its enrolled anchor and predecessor"
    );
    if let Some(previous) = previous {
        let predecessor = Signed::verify(
            row.get::<_, Option<Vec<u8>>>(11)
                .context("Missing placement predecessor payload")?,
            row.get::<_, Option<Vec<u8>>>(12)
                .context("Missing placement predecessor signature")?,
            &key,
        )?;
        ensure!(
            predecessor.sha256 == previous && transition(Some(&predecessor), &current)?,
            "Stored placement does not link its authenticated predecessor"
        );
    }
    Ok(Some(current))
}

fn consistent_anchor(anchor: Option<i64>, latest: Option<i64>) -> bool {
    anchor == latest
}

async fn check_history(
    db: &impl GenericClient,
    scope: &str,
    epoch: i64,
    policy: &Policy,
) -> Result<()> {
    let key = policy.key()?;
    let mut verified: Option<Signed> = None;
    let mut cursor = 0;
    while cursor < epoch {
        let rows = db
            .query(
                "SELECT epoch,payload_sha256,payload,signature FROM cp_placement_history
             WHERE scope=$1 AND epoch>$2 AND epoch<=$3 ORDER BY epoch LIMIT $4",
                &[&scope, &cursor, &epoch, &HISTORY_PAGE],
            )
            .await?;
        ensure!(!rows.is_empty(), "Placement history has missing epochs");
        for row in rows {
            let route = Signed::verify(row.get(2), row.get(3), &key)?;
            ensure!(
                route.claims.epoch == row.get::<_, i64>(0)
                    && route.sha256 == row.get::<_, &str>(1)
                    && route.claims.authority == policy.authority
                    && scope_for(&route.claims.tenant, &route.claims.project) == scope
                    && transition(verified.as_ref(), &route)?,
                "Invalid signed placement history"
            );
            cursor = route.claims.epoch;
            verified = Some(route);
        }
    }
    Ok(())
}

async fn active(
    db: &impl GenericClient,
    settings: &Settings,
    scope: &str,
    expected_epoch: Option<i64>,
) -> Result<(i64, Option<u64>)> {
    let policy = settings.placement.as_ref();
    let stored = stored(db, scope, policy).await?;
    let epoch = stored.as_ref().map_or(0, |r| r.claims.epoch);
    ensure!(
        expected_epoch.is_none_or(|expected| expected == epoch),
        "Placement epoch changed; restart the process"
    );
    let Some(route) = stored else {
        ensure!(
            policy.is_none(),
            "Configured placement scope has no enrolled route"
        );
        return Ok((0, None));
    };
    require_local(settings, &route, now(db).await?)?;
    Ok((epoch, Some(route.claims.expires_at as u64)))
}

fn require_local(settings: &Settings, route: &Signed, now: i64) -> Result<()> {
    let policy = settings
        .placement
        .as_ref()
        .context("Missing placement settings")?;
    ensure!(
        route.claims.region == settings.region
            && route.claims.cell == policy.cell
            && route.claims.state == RouteState::Active
            && route.claims.current(now),
        "Placement is not active for this cell and region"
    );
    Ok(())
}

fn scopes(members: &[Access]) -> BTreeMap<&str, &Access> {
    members
        .iter()
        .map(|member| (member.scope.as_str(), member))
        .collect()
}

const KEY_EXPR: &str = "hashtextextended('contextplay.placement:' || $1::text,0)";

async fn try_lock(db: &impl GenericClient, scope: &str, kind: &str) -> Result<bool> {
    // Only internal constants select lock function and duration.
    let sql = format!("SELECT {kind}({KEY_EXPR})");
    Ok(db.query_one(&sql, &[&scope]).await?.get(0))
}

async fn lock(db: &impl GenericClient, scope: &str, kind: &str) -> Result<()> {
    ensure!(try_lock(db, scope, kind).await?, "Placement scope is busy");
    Ok(())
}

/// Verify enrolled routes on startup without taking a permanent placement lock.
pub(super) async fn startup(
    tx: &Transaction<'_>,
    settings: &Settings,
    _config: &Config,
    members: &[Access],
) -> Result<BTreeMap<String, i64>> {
    let mut epochs = BTreeMap::new();
    let mut earliest: Option<u64> = None;
    for scope in scopes(members).keys() {
        lock(tx, scope, "pg_try_advisory_xact_lock_shared").await?;
        let (epoch, expiry) = active(tx, settings, scope, None).await?;
        if let Some(expiry) = expiry {
            earliest = Some(earliest.map_or(expiry, |old| old.min(expiry)));
            let policy = settings
                .placement
                .as_ref()
                .context("Missing placement settings")?;
            check_history(tx, scope, epoch, policy).await?;
        }
        epochs.insert((*scope).to_owned(), epoch);
    }
    if let Some(expiry) = earliest {
        ensure!(
            expiry > u64::try_from(now(tx).await?)?,
            "Placement expired during startup"
        );
    }
    Ok(epochs)
}

/// Authenticate each enrolled scope's actual snapshot on the selected volume.
pub(super) async fn verify_volume(
    tx: &Transaction<'_>,
    settings: &Settings,
    members: &[Access],
) -> Result<()> {
    if settings.placement.is_none() {
        return Ok(());
    }
    for (scope, member) in scopes(members) {
        let object: Option<String> = tx
            .query_one(
                "SELECT object_id FROM cp_projects WHERE scope=$1 FOR SHARE",
                &[&scope],
            )
            .await?
            .get(0);
        key_guard::authenticate_state(tx, member, &settings.objects, object.as_deref())
            .await
            .context("Could not authenticate state on the startup placement volume")?;
    }
    Ok(())
}

/// Hold a shared placement lock for the database connection, including unenrolled scopes.
pub(super) async fn connect(team: &Team, db: &Client, scope: &str) -> Result<()> {
    lock(db, scope, "pg_try_advisory_lock_shared").await?;
    recheck(team, scope, db).await
}

/// Recheck the pinned process epoch and lease before committing work on a guarded connection.
pub(super) async fn recheck(team: &Team, scope: &str, tx: &impl GenericClient) -> Result<()> {
    let epoch = *team
        .placement_epochs
        .get(scope)
        .context("Unknown placement scope")?;
    active(tx, &team.settings, scope, Some(epoch)).await?;
    Ok(())
}

/// Bind caller-supplied route hashes to the authenticated scope before accepting a body.
pub(super) async fn check_hash(
    team: &Team,
    scope: &str,
    db: &Client,
    expected: &str,
) -> Result<()> {
    let epoch = *team
        .placement_epochs
        .get(scope)
        .context("Unknown placement scope")?;
    let signed = stored(db, scope, team.settings.placement.as_ref())
        .await?
        .context("Missing signed placement route")?;
    ensure!(
        signed.claims.epoch == epoch && signed.sha256 == expected,
        "Signed placement hash or process epoch changed"
    );
    require_local(&team.settings, &signed, now(db).await?)
}

/// Check worker or telemetry eligibility without retaining a session lock.
pub(super) async fn eligible(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<bool> {
    let Some(epoch) = team.placement_epochs.get(scope) else {
        return Ok(false);
    };
    if !try_lock(tx, scope, "pg_try_advisory_xact_lock_shared").await? {
        return Ok(false);
    }
    match active(tx, &team.settings, scope, Some(*epoch)).await {
        Ok(_) => Ok(true),
        Err(error) if error.is::<tokio_postgres::Error>() => Err(error),
        Err(_) => Ok(false),
    }
}

async fn read_bounded(path: &Path, limit: u64) -> Result<Vec<u8>> {
    ensure!(
        tokio::fs::metadata(path).await?.is_file(),
        "Placement input must be a regular file"
    );
    let file = tokio::fs::File::open(path).await?;
    ensure!(
        file.metadata().await?.is_file(),
        "Placement input must be a regular file"
    );
    let mut bytes = Vec::new();
    file.take(limit + 1).read_to_end(&mut bytes).await?;
    ensure!(
        bytes.len() as u64 <= limit,
        "Placement input exceeds its size limit"
    );
    Ok(bytes)
}

async fn read_routes(routes: &Path, policy_path: &Path, key: &VerifyingKey) -> Result<Vec<Signed>> {
    ensure!(
        !routes.as_os_str().is_empty() && routes.is_relative(),
        "Placement routes must be relative to their settings"
    );
    let settings = tokio::fs::canonicalize(policy_path).await?;
    let path = settings
        .parent()
        .context("Invalid placement settings directory")?
        .join(routes);
    let bytes = read_bounded(&path, MAX_FILE).await?;
    let routes: Vec<Envelope> =
        serde_json::from_slice(&bytes).context("Invalid placement route file")?;
    ensure!(
        (1..=MAX_ROUTES).contains(&routes.len()),
        "Invalid placement route count"
    );
    routes
        .into_iter()
        .map(|envelope| Signed::decode(envelope, key))
        .collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RoutingPolicy {
    tenant: String,
    authority: String,
    region: String,
    public_key: String,
    routes: PathBuf,
    cells: BTreeMap<String, Endpoint>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Endpoint {
    api: String,
    collector: Option<String>,
}

/// Resolve one verified route using only the operator's local cell endpoint map.
pub(super) async fn resolve(
    path: &Path,
    project: &str,
    capture: bool,
) -> Result<(String, i64, String)> {
    let raw = read_bounded(path, MAX_PAYLOAD as u64).await?;
    // YAML Value parsing rejects duplicate mapping keys, including in the cell map.
    let yaml: serde_yaml::Value =
        serde_yaml::from_slice(&raw).context("Invalid placement routing YAML")?;
    let policy: RoutingPolicy =
        serde_yaml::from_value(yaml).context("Invalid placement routing settings")?;
    ensure!(
        (1..=256).contains(&policy.tenant.len())
            && label(&policy.authority)
            && label(&policy.region)
            && (1..=64).contains(&policy.cells.len())
            && policy.cells.keys().all(|name| label(name)),
        "Invalid placement routing scope or cell map"
    );
    let key = verification_key(&policy.public_key)?;
    let routes = read_routes(&policy.routes, path, &key).await?;
    let mut matches = routes.into_iter().filter(|route| {
        let claims = &route.claims;
        claims.tenant == policy.tenant
            && claims.project == project
            && claims.region == policy.region
            && claims.authority == policy.authority
    });
    let route = matches
        .next()
        .context("No signed placement route matches the configured scope")?;
    ensure!(matches.next().is_none(), "Ambiguous signed placement route");
    let now = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())?;
    ensure!(
        route.claims.state == RouteState::Active && route.claims.current(now),
        "Signed placement route is not active"
    );
    let endpoint = policy
        .cells
        .get(&route.claims.cell)
        .context("No local endpoint for the signed placement cell")?;
    let url = if capture {
        endpoint
            .collector
            .as_deref()
            .context("No local collector endpoint for the signed placement cell")?
    } else {
        &endpoint.api
    };
    ensure!(!url.is_empty(), "Empty local placement endpoint");
    Ok((url.to_owned(), route.claims.epoch, route.sha256))
}

async fn install_route(
    tx: &Transaction<'_>,
    settings: &Settings,
    policy: &Policy,
    member: &Access,
    next: &Signed,
    key: &VerifyingKey,
) -> Result<bool> {
    let scope = member.scope.as_str();
    let current = stored(tx, scope, Some(policy)).await?;
    if let Some(route) = &current {
        check_history(tx, scope, route.claims.epoch, policy).await?;
    }
    if !transition(current.as_ref(), next)? {
        return Ok(false);
    }
    let claims = &next.claims;
    let object: Option<String> = tx
        .query_opt(
            "SELECT object_id FROM cp_projects WHERE scope=$1 FOR UPDATE NOWAIT",
            &[&scope],
        )
        .await?
        .and_then(|row| row.get(0));
    let must_drain = claims.state == RouteState::Frozen
        || current
            .as_ref()
            .is_none_or(|old| old.claims.cell != claims.cell);
    if must_drain {
        let running: bool = tx
            .query_one(
                "SELECT EXISTS (SELECT 1 FROM cp_jobs WHERE scope=$1 AND state='running'
                AND lease_until>clock_timestamp())",
                &[&scope],
            )
            .await?
            .get(0);
        ensure!(
            !running,
            "Unexpired placement jobs must drain before a freeze or owner change"
        );
    }
    if claims.state == RouteState::Active {
        key_guard::authenticate_state(tx, member, &settings.objects, object.as_deref())
            .await
            .context("Could not authenticate state for placement activation")?;
    }
    ensure!(
        claims.current(now(tx).await?),
        "Placement expired before installation"
    );
    tx.execute(
        "INSERT INTO cp_placement_history(scope,epoch,payload_sha256,payload,signature) VALUES ($1,$2,$3,$4,$5)",
        &[&scope,&claims.epoch,&next.sha256,&next.payload,&next.signature],
    ).await?;
    let public_key = key.as_bytes().as_slice();
    tx.execute(
        "INSERT INTO cp_placement_anchors(scope,tenant,project,region,authority,public_key,epoch,payload_sha256)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8)
         ON CONFLICT(scope) DO UPDATE SET epoch=excluded.epoch,payload_sha256=excluded.payload_sha256",
        &[&scope,&claims.tenant,&claims.project,&claims.region,&claims.authority,&public_key,&claims.epoch,&next.sha256],
    ).await?;
    Ok(true)
}

/// Read and atomically install the operator's independently signed route file.
pub(super) async fn install(
    tx: &Transaction<'_>,
    settings: &Settings,
    config: &Config,
    members: &[Access],
    team_path: &Path,
) -> Result<Value> {
    let policy = settings
        .placement
        .as_ref()
        .context("Placement settings are required for installation")?;
    let key = policy.key()?;
    let routes = read_routes(&policy.routes, team_path, &key).await?;
    let members = scopes(members);
    let mut requested = BTreeMap::new();
    let checked_at = now(tx).await?;
    for route in routes {
        let claims = &route.claims;
        let scope = scope_for(&claims.tenant, &claims.project);
        ensure!(
            claims.authority == policy.authority
                && claims.project == config.project
                && claims.region == settings.region
                && claims.cell == policy.cell
                && claims.current(checked_at)
                && members.contains_key(scope.as_str()),
            "Signed placement is not current for the configured authority, scope, region and cell"
        );
        ensure!(
            requested.insert(scope, route).is_none(),
            "Duplicate placement scope in route file"
        );
    }
    for scope in requested.keys() {
        lock(tx, scope, "pg_try_advisory_xact_lock").await?;
    }
    let mut result = Vec::new();
    for (scope, route) in &requested {
        let member = members
            .get(scope.as_str())
            .context("Unknown signed placement scope")?;
        let changed = install_route(tx, settings, policy, member, route, &key).await?;
        let claims = &route.claims;
        result.push(json!({
            "tenant":claims.tenant,"project":claims.project,"region":claims.region,"cell":claims.cell,
            "epoch":claims.epoch,"state":if claims.state == RouteState::Active {"active"} else {"frozen"},
            "payload_sha256":route.sha256,"expires_at":claims.expires_at,"changed":changed
        }));
    }
    let checked_at = now(tx).await?;
    ensure!(
        requested
            .values()
            .all(|route| route.claims.current(checked_at)),
        "Placement expired before installation"
    );
    Ok(json!({"routes":result}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key() -> SigningKey {
        SigningKey::from_bytes(&[7; 32])
    }

    fn claims(epoch: i64, state: &str, cell: &str, parent: Option<&str>) -> Value {
        json!({"format":1,"authority":"operator","tenant":"tenant","project":"project",
            "region":"east","cell":cell,"legal_regions":["east","west"],
            "epoch":epoch,"state":state,"previous_sha256":parent,"issued_at":100,"expires_at":200})
    }

    fn from_raw(raw: Vec<u8>, domain: &[u8]) -> Result<Signed> {
        let signer = key();
        let mut message = domain.to_vec();
        message.extend_from_slice(&raw);
        let signature = signer.sign(&message).to_bytes().to_vec();
        Signed::verify(raw, signature, &signer.verifying_key())
    }

    fn signed(value: &Value) -> Signed {
        from_raw(serde_json::to_vec(value).unwrap(), DOMAIN).unwrap()
    }

    #[test]
    fn placement_signatures_bind_raw_utf8_with_one_domain_separator() {
        let value = claims(1, "active", "cell-a", None);
        let raw = serde_json::to_vec_pretty(&value).unwrap();
        let verified = from_raw(raw.clone(), b"contextplay.placement.v1\0").unwrap();
        assert_eq!(verified.sha256, format!("{:x}", Sha256::digest(&raw)));
        assert!(from_raw(raw.clone(), b"contextplay.placement.v1").is_err());
        assert!(from_raw(raw.clone(), b"contextplay.placement.v1\0\0").is_err());
        assert!(from_raw(raw, b"contextplay.placement.v1\\0").is_err());
    }

    #[test]
    fn placement_schema_and_lifetime_are_strict() {
        let base = claims(1, "active", "cell-a", None);
        let raw = serde_json::to_string(&base).unwrap();
        let duplicate = raw.replacen("\"epoch\":1", "\"epoch\":1,\"epoch\":1", 1);
        assert!(from_raw(duplicate.into_bytes(), DOMAIN).is_err());
        let route = signed(&base);
        assert!(!route.claims.current(99));
        assert!(route.claims.current(100));
        assert!(route.claims.current(199));
        assert!(!route.claims.current(200));
        for key in ["previous_sha256", "authority", "legal_regions", "format"] {
            let mut invalid = base.clone();
            invalid.as_object_mut().unwrap().remove(key);
            assert!(from_raw(serde_json::to_vec(&invalid).unwrap(), DOMAIN).is_err());
        }
        for (key, value) in [
            ("unknown", json!(0)),
            ("previous_sha256", json!(1)),
            ("legal_regions", json!(["east", "east"])),
            ("legal_regions", json!(["west"])),
            ("state", json!("frozen")),
            ("state", json!("unknown")),
            ("expires_at", json!(86_501)),
            ("issued_at", json!(0)),
        ] {
            let mut invalid = base.clone();
            invalid[key] = value;
            assert!(
                from_raw(serde_json::to_vec(&invalid).unwrap(), DOMAIN).is_err(),
                "{key}"
            );
        }
    }

    #[test]
    fn placement_requires_linked_epochs_and_a_freeze_before_move() {
        let a = signed(&claims(1, "active", "cell-a", None));
        assert!(transition(None, &a).unwrap());
        assert!(!transition(Some(&a), &a).unwrap());
        let renewal = signed(&claims(2, "active", "cell-a", Some(&a.sha256)));
        assert!(transition(Some(&a), &renewal).unwrap());
        let direct = signed(&claims(2, "active", "cell-b", Some(&a.sha256)));
        assert!(transition(Some(&a), &direct).is_err());
        let frozen = signed(&claims(2, "frozen", "cell-a", Some(&a.sha256)));
        assert!(transition(Some(&a), &frozen).unwrap());
        let moved = signed(&claims(3, "active", "cell-b", Some(&frozen.sha256)));
        assert!(transition(Some(&frozen), &moved).unwrap());
        let foreign = signed(&json!({
            "region":"west","authority":"operator","format":1,"tenant":"tenant","project":"project",
            "cell":"cell-b","legal_regions":["east","west"],"epoch":3,"state":"active",
            "previous_sha256":frozen.sha256,"issued_at":100,"expires_at":200
        }));
        assert!(transition(Some(&frozen), &foreign).is_err());
        assert!(transition(Some(&a), &moved).is_err());
        assert!(transition(None, &moved).is_err());
        assert!(transition(Some(&moved), &a).is_err());
    }

    #[test]
    fn placement_settings_reject_key_reuse() {
        let signer = key();
        let policy = Policy {
            cell: "cell-a".into(),
            public_key: STANDARD.encode(signer.verifying_key()),
            authority: "operator".into(),
            routes: PathBuf::from("routes.json"),
        };
        assert!(policy.validate("east", [0; 32]).is_ok());
        assert!(
            policy
                .validate("east", signer.verifying_key().to_bytes())
                .is_err()
        );
        assert!(policy.validate("", [0; 32]).is_err());
    }

    #[test]
    fn placement_rejects_orphaned_or_rolled_back_anchors() {
        assert!(consistent_anchor(None, None));
        assert!(consistent_anchor(Some(3), Some(3)));
        assert!(!consistent_anchor(None, Some(3)));
        assert!(!consistent_anchor(Some(2), Some(3)));
        assert!(!consistent_anchor(Some(3), None));
    }

    #[test]
    fn placement_history_links_exact_raw_predecessor_bytes() {
        let first = claims(1, "active", "cell-a", None);
        let a = signed(&first);
        let different = from_raw(serde_json::to_vec_pretty(&first).unwrap(), DOMAIN).unwrap();
        let frozen = signed(&claims(2, "frozen", "cell-a", Some(&a.sha256)));
        assert!(transition(Some(&a), &frozen).unwrap());
        assert!(transition(Some(&different), &frozen).is_err());
        let skipped = signed(&claims(3, "active", "cell-b", Some(&a.sha256)));
        assert!(transition(Some(&a), &skipped).is_err());
    }
}
