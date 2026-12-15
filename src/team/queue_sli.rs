//! First-claim and call-quota indicators for the interactive team queue.

use super::*;

/// Record only eligible interactive heads with insufficient rolling call credit.
/// Observation errors roll back to the savepoint so the scheduler can proceed.
pub(super) async fn observe_quota(
    tx: &mut Transaction<'_>,
    scopes: &[String],
    blocked_ids: &[&str],
    poll_ms: u64,
) -> Result<()> {
    let savepoint = tx.savepoint("queue_objectives").await?;
    let update = async {
        let prior = savepoint.query_one(
            "SELECT current_setting('lock_timeout'),current_setting('statement_timeout')",
            &[],
        ).await?;
        let lock_timeout: &str = prior.get(0);
        let statement_timeout: &str = prior.get(1);
        savepoint
            .batch_execute("SET LOCAL lock_timeout='5ms'; SET LOCAL statement_timeout='25ms'")
            .await?;
        let maximum_gap_ms = i64::try_from(poll_ms.saturating_mul(2).min(60_000))?;
        savepoint
            .execute(
                "WITH observed AS (
                    SELECT scope,id,id=ANY($2) AND state='queued' AND fence=0 AS blocked
                    FROM cp_jobs
                    WHERE scope=ANY($1)
                      AND (sli_quota_last_seen IS NOT NULL OR
                           (id=ANY($2) AND sli_admitted_at IS NOT NULL AND NOT batch))
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE cp_jobs job
                SET sli_quota_last_seen=CASE WHEN observed.blocked THEN statement_timestamp() END,
                    sli_quota_observations=job.sli_quota_observations+observed.blocked::integer,
                    sli_quota_episodes=job.sli_quota_episodes+
                        CASE WHEN observed.blocked AND (job.sli_quota_last_seen IS NULL
                          OR statement_timestamp()-job.sli_quota_last_seen
                                NOT BETWEEN interval '0 ms' AND $3::bigint * interval '1 ms')
                        THEN 1 ELSE 0 END,
                    sli_quota_observed_ms=job.sli_quota_observed_ms+
                        CASE WHEN observed.blocked
                          AND statement_timestamp()-job.sli_quota_last_seen
                              BETWEEN interval '0 ms' AND $3::bigint * interval '1 ms'
                        THEN floor(extract(epoch FROM statement_timestamp()-job.sli_quota_last_seen)*1000)::bigint
                        ELSE 0 END
                FROM observed
                WHERE job.scope=observed.scope AND job.id=observed.id",
                &[&scopes, &blocked_ids, &maximum_gap_ms],
            )
            .await?;
        savepoint
            .query_one(
                "SELECT set_config('lock_timeout',$1,true),set_config('statement_timeout',$2,true)",
                &[&lock_timeout, &statement_timeout],
            )
            .await?;
        Ok::<_, anyhow::Error>(())
    }
    .await;
    if update.is_ok() {
        savepoint.commit().await?;
    } else {
        savepoint.rollback().await?;
    }
    Ok(())
}

/// Report the tenant's interactive admission cohort. Pending ages form a lower
/// bound for the eventual first-claim percentile, including overdue jobs.
pub(super) async fn report(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<Value> {
    let target_ms = team.settings.objectives.queue_ms;
    let row = tx
        .query_one(
            "WITH cohort AS (
                SELECT state, sli_admitted_at, first_claimed, sli_quota_observations,
                    sli_quota_observed_ms,sli_quota_episodes,
                    (sli_admitted_at>statement_timestamp() OR coalesce(
                        first_claimed<sli_admitted_at OR first_claimed>statement_timestamp(),false
                    )) AS clock_invalid,
                    ceil(extract(epoch FROM
                        coalesce(first_claimed,statement_timestamp())-sli_admitted_at)*1000)::bigint AS delay
                FROM cp_jobs WHERE scope=$1 AND NOT batch
                  AND coalesce(sli_admitted_at,created)>=statement_timestamp()-interval '30 days'
            ), eligible AS (
                SELECT * FROM cohort WHERE sli_admitted_at IS NOT NULL AND NOT clock_invalid
                  AND (first_claimed IS NOT NULL OR state IN ('queued','running'))
            )
            SELECT
                (SELECT count(*) FROM cohort WHERE sli_admitted_at IS NULL),
                (SELECT count(*) FROM cohort WHERE sli_admitted_at IS NOT NULL
                   AND first_claimed IS NULL AND state='cancelled'),
                count(*), count(first_claimed),
                count(*) FILTER (WHERE first_claimed IS NOT NULL AND delay <= $2),
                count(*) FILTER (WHERE first_claimed IS NOT NULL AND delay > $2),
                count(*) FILTER (WHERE first_claimed IS NULL AND delay <= $2),
                count(*) FILTER (WHERE first_claimed IS NULL AND delay > $2),
                percentile_disc(0.95) WITHIN GROUP (ORDER BY delay),
                (SELECT count(*) FROM cohort WHERE sli_quota_observations > 0),
                (SELECT coalesce(sum(sli_quota_observations),0)::bigint FROM cohort),
                (SELECT coalesce(sum(sli_quota_observed_ms),0)::bigint FROM cohort),
                (SELECT coalesce(sum(sli_quota_episodes),0)::bigint FROM cohort),
                (SELECT count(*) FROM cp_jobs WHERE scope=$1 AND NOT batch AND state='queued'
                  AND first_claimed IS NULL AND sli_admitted_at<statement_timestamp()-interval '30 days'),
                (SELECT count(*) FROM cohort WHERE clock_invalid)
            FROM eligible",
            &[&scope, &target_ms],
        )
        .await?;
    let eligible = row.get::<_, i64>(2);
    let on_time = row.get::<_, i64>(4);
    let late = row.get::<_, i64>(5);
    let overdue = row.get::<_, i64>(7);
    let status = if eligible == 0 {
        "no_data"
    } else if on_time.saturating_mul(100) >= eligible.saturating_mul(95) {
        "met"
    } else if late.saturating_add(overdue).saturating_mul(100) > eligible.saturating_mul(5) {
        "missed"
    } else {
        "pending"
    };
    Ok(json!({
        "window_days":30,"target_ms":target_ms,"status":status,
        "admitted":eligible,"started":row.get::<_,i64>(3),"on_time":on_time,"late":late,
        "pending":row.get::<_,i64>(6),"overdue":overdue,"p95_ms":row.get::<_,Option<i64>>(8),
        "legacy_unknown":row.get::<_,i64>(0),"cancelled_before_dispatch":row.get::<_,i64>(1),
        "unclaimed_older_than_window":row.get::<_,i64>(13),"clock_invalid":row.get::<_,i64>(14),
        "quota":{"blocked_jobs":row.get::<_,i64>(9),"observations":row.get::<_,i64>(10),
            "observed_wait_ms":row.get::<_,i64>(11),"episodes":row.get::<_,i64>(12)}
    }))
}
