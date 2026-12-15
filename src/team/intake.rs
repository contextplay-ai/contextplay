//! Shared capture admission under the tenant-project snapshot transaction.
use super::*;
use std::collections::BTreeSet;

const WINDOW: i64 = 60;
const RETENTION_WINDOW: i64 = WINDOW + 1;
const PENDING: &str = "contextplay.intake_reservation";

type Usage = [u128; 3];

#[derive(Clone, Copy, PartialEq, Eq)]
struct Limits {
    batches: i64,
    events: i64,
    bytes: i64,
    snapshot_bytes: i64,
}

impl Limits {
    fn configured(settings: &Settings) -> Self {
        let p = &settings.collector;
        Self {
            batches: p.batches_per_minute,
            events: p.events_per_minute,
            bytes: p.bytes_per_minute,
            snapshot_bytes: p.snapshot_bytes,
        }
    }

    fn usage(self) -> Usage {
        [
            self.batches as u128,
            self.events as u128,
            self.bytes as u128,
        ]
    }

    fn public(self) -> Value {
        json!({"batches_per_minute":self.batches,"events_per_minute":self.events,
            "bytes_per_minute":self.bytes,"snapshot_bytes":self.snapshot_bytes})
    }
}

struct Pin {
    epoch: i64,
    digest: String,
    limits: Limits,
}

async fn saved(tx: &Transaction<'_>, scope: &str) -> Result<Option<Pin>> {
    Ok(tx.query_opt(
        "SELECT epoch,policy_sha256,batches_per_minute,events_per_minute,bytes_per_minute,snapshot_bytes
         FROM cp_intake_policies WHERE scope=$1",
        &[&scope],
    ).await?.map(|row| Pin {
        epoch: row.get(0),
        digest: row.get(1),
        limits: Limits {batches:row.get(2),events:row.get(3),bytes:row.get(4),snapshot_bytes:row.get(5)},
    }))
}

fn digest(settings: &Settings, scope: &str) -> Result<Option<String>> {
    if !settings.collector.enabled {
        return Ok(None);
    }
    let mut policy = serde_json::to_value(&settings.collector)?;
    policy
        .as_object_mut()
        .context("Invalid collector policy")?
        .remove("replaces");
    let [tenant, _]: [String; 2] = serde_json::from_str(scope)?;
    let members = &settings
        .tenants
        .iter()
        .find(|candidate| candidate.name == tenant)
        .context("Unknown collector intake tenant")?
        .members;
    let access: BTreeMap<_, _> = members
        .iter()
        .map(|member| {
            let roles: BTreeSet<_> = member.roles.iter().collect();
            (
                &member.actor,
                json!([roles, member.identity, member.token_env]),
            )
        })
        .collect();
    let authority = json!({
        "source_grants":settings.source_grants.as_deref().map(governance::path_digest).transpose()?,
        "federation":settings.federation.as_ref().map(identity::Federation::governance_authority).transpose()?,
        "signing_key_id":settings.signing_key_id,
        "signing_epoch":settings.signing_epoch,
        "members":access,
    });
    let bytes = serde_json_canonicalizer::to_vec(&json!([
        "contextplay.collector-intake.v1",
        scope,
        settings.region,
        policy,
        authority
    ]))?;
    Ok(Some(format!("{:x}", Sha256::digest(bytes))))
}

/// Install or advance collector pins during the shared migration transaction.
pub(super) async fn bind(
    tx: &Transaction<'_>,
    settings: &Settings,
    members: &[Access],
) -> Result<()> {
    let policy = &settings.collector;
    let scopes: BTreeMap<_, _> = members.iter().map(|a| (&a.scope, &a.tenant)).collect();
    ensure!(
        policy
            .replaces
            .iter()
            .all(|(tenant, hash)| scopes.values().any(|name| *name == tenant)
                && hash.len() == 64
                && hash
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))),
        "Collector replacements require known tenants and lowercase SHA-256 digests"
    );
    for (scope, tenant) in scopes {
        let current = saved(tx, scope).await?;
        let expected = digest(settings, scope)?;
        let Some(expected) = expected else {
            ensure!(
                current.is_none(),
                "Collector-bound scopes cannot reopen with collector admission disabled"
            );
            continue;
        };
        let epoch = i64::try_from(policy.epoch)?;
        if let Some(pin) = &current {
            if pin.epoch == epoch && pin.digest == expected {
                ensure!(
                    pin.limits == Limits::configured(settings),
                    "Collector policy limits do not match the pinned settings"
                );
                continue;
            }
            ensure!(
                pin.epoch.checked_add(1) == Some(epoch)
                    && policy.replaces.get(tenant) == Some(&pin.digest),
                "Collector policy changed without an exact next epoch and trusted replacement"
            );
        } else {
            ensure!(
                !policy.replaces.contains_key(tenant),
                "Collector replacement requires a current database binding"
            );
        }
        // Capture admission holds this same row until it commits or rolls back.
        tx.query_one(
            "SELECT scope FROM cp_projects WHERE scope=$1 FOR UPDATE",
            &[&scope],
        )
        .await?;
        // A projection is disposable and must never outlive a policy rotation.
        tx.execute("DELETE FROM cp_workflow_reads WHERE scope=$1", &[&scope])
            .await?;
        let limits = Limits::configured(settings);
        tx.execute(
            "INSERT INTO cp_intake_policies
             (scope,epoch,policy_sha256,batches_per_minute,events_per_minute,bytes_per_minute,snapshot_bytes)
             VALUES($1,$2,$3,$4,$5,$6,$7)
             ON CONFLICT(scope) DO UPDATE SET epoch=excluded.epoch,policy_sha256=excluded.policy_sha256,
                 batches_per_minute=excluded.batches_per_minute,events_per_minute=excluded.events_per_minute,
                 bytes_per_minute=excluded.bytes_per_minute,snapshot_bytes=excluded.snapshot_bytes",
            &[&scope,&epoch,&expected,&limits.batches,&limits.events,&limits.bytes,&limits.snapshot_bytes],
        ).await?;
        let previous = current.as_ref().map(|pin| pin.digest.as_str());
        tx.execute(
            "INSERT INTO cp_intake_history(scope,epoch,previous_sha256,policy_sha256) VALUES ($1,$2,$3,$4)",
            &[&scope,&epoch,&previous,&expected],
        ).await?;
    }
    Ok(())
}

/// Enforce the current pin even when this process has admission disabled.
pub(super) async fn check(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<()> {
    let expected = digest(&team.settings, scope)?;
    let current = saved(tx, scope).await?;
    ensure!(
        current.as_ref().map(|pin| pin.digest.as_str()) == expected.as_deref(),
        "Collector policy binding changed"
    );
    if let Some(pin) = current {
        ensure!(
            pin.epoch == i64::try_from(team.settings.collector.epoch)?
                && pin.limits == Limits::configured(&team.settings),
            "Collector policy limits or epoch do not match the pinned settings"
        );
    }
    Ok(())
}

#[derive(Deserialize, serde::Serialize)]
struct Reservation {
    scope: String,
    second: i64,
    events: i64,
    bytes: i64,
}

async fn pending(tx: &Transaction<'_>) -> Result<Option<Reservation>> {
    let setting: Option<String> = tx
        .query_one("SELECT nullif(current_setting($1,true),'')", &[&PENDING])
        .await?
        .get(0);
    setting
        .map(|value| serde_json::from_str(&value).context("Invalid collector reservation"))
        .transpose()
}

async fn remember(tx: &Transaction<'_>, value: &str) -> Result<()> {
    tx.query_one("SELECT set_config($1,$2,true)", &[&PENDING, &value])
        .await?;
    Ok(())
}

#[derive(Clone, Copy)]
struct Bucket {
    second: i64,
    usage: Usage,
}

fn add(left: Usage, right: Usage) -> Usage {
    [left[0] + right[0], left[1] + right[1], left[2] + right[2]]
}

fn fits(current: Usage, wanted: Usage, limits: Usage) -> bool {
    add(current, wanted)
        .into_iter()
        .zip(limits)
        .all(|(used, limit)| used <= limit)
}

fn retry_after(
    now: i64,
    buckets: &[Bucket],
    mut used: Usage,
    wanted: Usage,
    limits: Usage,
) -> Option<i64> {
    if fits(used, wanted, limits) {
        return None;
    }
    for bucket in buckets {
        used = [
            used[0] - bucket.usage[0],
            used[1] - bucket.usage[1],
            used[2] - bucket.usage[2],
        ];
        if fits(used, wanted, limits) {
            return Some(
                (bucket.second + RETENTION_WINDOW + 1 - now).clamp(1, RETENTION_WINDOW + 1),
            );
        }
    }
    Some(RETENTION_WINDOW + 1)
}

// A backward wall-clock jump must not re-open buckets or create new past buckets.
async fn second(tx: &Transaction<'_>, scope: &str) -> Result<i64> {
    Ok(tx
        .query_one(
            "SELECT greatest(floor(extract(epoch FROM clock_timestamp()))::bigint,
            coalesce((SELECT max(bucket_second) FROM cp_intake_buckets WHERE scope=$1),0))",
            &[&scope],
        )
        .await?
        .get(0))
}

async fn window(tx: &Transaction<'_>, scope: &str, now: i64) -> Result<Vec<Bucket>> {
    Ok(tx
        .query(
            "SELECT bucket_second,batches,events,bytes FROM cp_intake_buckets
         WHERE scope=$1 AND bucket_second >= $2::bigint - $3::bigint ORDER BY bucket_second",
            &[&scope, &now, &RETENTION_WINDOW],
        )
        .await?
        .into_iter()
        .map(|row| Bucket {
            second: row.get(0),
            usage: [
                row.get::<_, i64>(1) as u128,
                row.get::<_, i64>(2) as u128,
                row.get::<_, i64>(3) as u128,
            ],
        })
        .collect())
}

async fn charge(
    tx: &Transaction<'_>,
    scope: &str,
    second: i64,
    events: i64,
    bytes: i64,
) -> Result<()> {
    tx.execute(
        "INSERT INTO cp_intake_buckets(scope,bucket_second,batches,events,bytes) VALUES ($1,$2,1,$3,$4)
         ON CONFLICT(scope,bucket_second) DO UPDATE SET batches=cp_intake_buckets.batches+1,
            events=cp_intake_buckets.events+excluded.events,bytes=cp_intake_buckets.bytes+excluded.bytes",
        &[&scope,&second,&events,&bytes],
    ).await?;
    // Keep an extra second for the final bounded authorization reads before commit.
    tx.execute(
        "DELETE FROM cp_intake_buckets WHERE scope=$1 AND bucket_second < $2::bigint - $3::bigint",
        &[&scope, &second, &RETENTION_WINDOW],
    )
    .await?;
    Ok(())
}

/// Charge a new batch only inside the same transaction that will commit its receipt.
pub(super) async fn reserve(
    team: &Team,
    tx: &Transaction<'_>,
    scope: &str,
    events: i64,
    bytes: i64,
) -> Result<Option<Reply>> {
    if !team.settings.collector.enabled {
        return Ok(None);
    }
    if events == 0 {
        return Ok(Some((
            StatusCode::UNPROCESSABLE_ENTITY,
            json!({"code":"INVALID_INPUT","message":"Supply one or more capture events"}),
        )));
    }
    ensure!(
        events >= 0 && bytes > 0 && pending(tx).await?.is_none(),
        "Invalid collector reservation"
    );
    let wanted = [1, events as u128, bytes as u128];
    let limits = Limits::configured(&team.settings).usage();
    if !fits([0; 3], wanted, limits) {
        return Ok(Some((
            StatusCode::PAYLOAD_TOO_LARGE,
            json!({"code":"COLLECTOR_BATCH_LIMIT","message":"Reduce the encoded batch size or event count",
                "retryable":false}),
        )));
    }
    let now = second(tx, scope).await?;
    let buckets = window(tx, scope, now).await?;
    let used = buckets
        .iter()
        .fold([0; 3], |usage, bucket| add(usage, bucket.usage));
    if let Some(seconds) = retry_after(now, &buckets, used, wanted, limits) {
        return Ok(Some((
            StatusCode::TOO_MANY_REQUESTS,
            json!({
                "code":"COLLECTOR_QUOTA","message":"Capture admission capacity is temporarily exhausted",
                "retryable":true,"retry_after_seconds":seconds
            }),
        )));
    }
    charge(tx, scope, now, events, bytes).await?;
    let reservation = Reservation {
        scope: scope.to_owned(),
        second: now,
        events,
        bytes,
    };
    remember(tx, &serde_json::to_string(&reservation)?).await?;
    Ok(None)
}

/// Move this transaction's single debit forward just before publishing its capture.
pub(super) async fn refresh(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<()> {
    if !team.settings.collector.enabled {
        return Ok(());
    }
    let reservation = pending(tx)
        .await?
        .context("Missing capture admission debit")?;
    ensure!(
        reservation.scope == scope,
        "Collector admission scope changed"
    );
    let now = second(tx, scope).await?;
    if now > reservation.second {
        let removed = tx
            .execute(
                "DELETE FROM cp_intake_buckets WHERE scope=$1 AND bucket_second=$2
                AND batches=1 AND events=$3 AND bytes=$4",
                &[
                    &scope,
                    &reservation.second,
                    &reservation.events,
                    &reservation.bytes,
                ],
            )
            .await?;
        if removed == 0 {
            let changed = tx
                .execute(
                    "UPDATE cp_intake_buckets SET batches=batches-1,events=events-$3,bytes=bytes-$4
                 WHERE scope=$1 AND bucket_second=$2 AND batches>1 AND events>=$3 AND bytes>$4",
                    &[
                        &scope,
                        &reservation.second,
                        &reservation.events,
                        &reservation.bytes,
                    ],
                )
                .await?;
            ensure!(changed == 1, "Collector admission debit changed");
        }
        charge(tx, scope, now, reservation.events, reservation.bytes).await?;
    }
    remember(tx, "").await?;
    Ok(())
}

/// Report only operator-facing policy and numeric scope usage.
pub(super) async fn report(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<Value> {
    let Some(pin) = saved(tx, scope).await? else {
        return Ok(
            json!({"enabled":false,"policy_sha256":null,"epoch":null,"limits":null,
            "batches_60s":0,"events_60s":0,"bytes_60s":0}),
        );
    };
    if digest(&team.settings, scope)?.as_deref() == Some(pin.digest.as_str()) {
        ensure!(
            pin.epoch == i64::try_from(team.settings.collector.epoch)?
                && pin.limits == Limits::configured(&team.settings),
            "Collector policy limits or epoch do not match the pinned settings"
        );
    }
    let now = second(tx, scope).await?;
    let used = window(tx, scope, now)
        .await?
        .into_iter()
        .fold([0; 3], |usage, bucket| add(usage, bucket.usage));
    let copies = tx.query_one(
        "SELECT count(*),coalesce(sum(octet_length(response)),0)::bigint FROM cp_workflow_reads WHERE scope=$1",
        &[&scope],
    ).await?;
    let [batches, events, bytes] = used.map(|count| u64::try_from(count).unwrap_or(u64::MAX));
    Ok(
        json!({"enabled":true,"policy_sha256":pin.digest,"epoch":pin.epoch,"limits":pin.limits.public(),
        "batches_60s":batches,"events_60s":events,"bytes_60s":bytes,
        "registry_rows":copies.get::<_,i64>(0),"registry_bytes":copies.get::<_,i64>(1)}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_spans_all_exhausted_dimensions() {
        let buckets = [
            Bucket {
                second: 40,
                usage: [1, 1, 4],
            },
            Bucket {
                second: 42,
                usage: [1, 4, 2],
            },
        ];
        let used = [2, 5, 6];
        assert_eq!(retry_after(100, &buckets, used, [1, 2, 3], [3, 8, 9]), None);
        assert_eq!(
            retry_after(100, &buckets, used, [1, 2, 3], [2, 5, 8]),
            Some(4)
        );
        assert_eq!(
            retry_after(100, &buckets, used, [1, 0, 1], [2, 6, 8]),
            Some(2)
        );
        assert_eq!(
            retry_after(100, &buckets, used, [1, 9, 1], [2, 6, 8]),
            Some(62)
        );
    }

    #[test]
    fn scope_region_and_active_policy_are_bound() {
        let mut settings: Settings =
            serde_yaml::from_str(include_str!("../../team.example.yaml")).unwrap();
        let tenant = settings.tenants[0].name.clone();
        let here = json!([tenant, "project-a"]).to_string();
        let other = json!([tenant, "project-b"]).to_string();
        settings.collector.enabled = false;
        assert_eq!(digest(&settings, &here).unwrap(), None);
        settings.collector.enabled = true;
        let expected = digest(&settings, &here).unwrap().unwrap();
        settings
            .collector
            .replaces
            .insert("tenant".into(), "a".repeat(64));
        assert_eq!(digest(&settings, &here).unwrap().unwrap(), expected);
        assert_ne!(digest(&settings, &other).unwrap().unwrap(), expected);
        settings.region = "other-region".into();
        assert_ne!(digest(&settings, &here).unwrap().unwrap(), expected);
        let region_hash = digest(&settings, &here).unwrap().unwrap();
        settings.collector.batches_per_minute += 1;
        let quota_hash = digest(&settings, &here).unwrap().unwrap();
        assert_ne!(quota_hash, region_hash);
        settings.tenants[0].members[0]
            .roles
            .push("collector".into());
        let membership_hash = digest(&settings, &here).unwrap().unwrap();
        assert_ne!(membership_hash, quota_hash);
        settings.source_grants = Some(PathBuf::from("/operator/intake-grants.yaml"));
        assert_ne!(digest(&settings, &here).unwrap().unwrap(), membership_hash);
    }
}
