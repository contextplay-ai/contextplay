//! Aggregate closed server outcomes into operator-facing service indicators.
use super::*;

const WINDOW: i64 = 30 * 24 * 60;

#[derive(Default)]
struct Counts {
    classes: BTreeMap<String, i64>,
    bins: BTreeMap<i32, i64>,
    on_time: i64,
    oldest: Option<i64>,
    newest: Option<i64>,
}

impl Counts {
    fn add(&mut self, class: &str, upper: i32, target: u32, n: i64, first: i64, last: i64) {
        *self.classes.entry(class.to_owned()).or_default() += n;
        self.oldest = Some(self.oldest.map_or(first, |v| v.min(first)));
        self.newest = Some(self.newest.map_or(last, |v| v.max(last)));
        if class == "ok" {
            *self.bins.entry(upper).or_default() += n;
            if upper > 0 && upper as u32 <= target {
                self.on_time += n
            }
        }
    }
    fn count(&self, class: &str) -> i64 {
        self.classes.get(class).copied().unwrap_or_default()
    }
    fn eligible(&self) -> i64 {
        ["ok", "error", "overloaded", "timeout", "interrupted"]
            .iter()
            .map(|name| self.count(name))
            .sum()
    }
    fn burn(&self, goal: f64) -> Option<f64> {
        fraction(self.eligible() - self.count("ok"), self.eligible()).map(|r| r / (1.0 - goal))
    }
    fn percentile(&self, pct: i64) -> Option<i32> {
        let n = self.count("ok");
        if n == 0 {
            return None;
        }
        let mut seen = 0;
        for (ms, count) in self.bins.range(1..) {
            seen += count;
            if seen * 100 >= n * pct {
                return Some(*ms);
            }
        }
        None
    }
    fn describe(&self, target: u32) -> Value {
        let eligible = self.eligible();
        let ok = self.count("ok");
        json!({"eligible":eligible,"success":ok,"failed":eligible-ok,"success_fraction":fraction(ok,eligible),
            "on_time":self.on_time,"within_target_fraction":fraction(self.on_time,eligible),"target_ms":target,
            "p95_upper_ms":self.percentile(95),"p99_upper_ms":self.percentile(99),
            "overflow":self.bins.get(&0).copied().unwrap_or_default(),
            "denied":self.count("denied"),"limited":self.count("limited"),
            "invalid":self.count("invalid"),"conflicts":self.count("conflict"),"duplicates":self.count("duplicate"),
            "errors":self.count("error"),"overloaded":self.count("overloaded"),
            "timeouts":self.count("timeout"),"interrupted":self.count("interrupted"),
            "first_minute_unix":self.oldest.map(|v|v*60),"last_minute_unix":self.newest.map(|v|v*60)})
    }
}

fn fraction(a: i64, b: i64) -> Option<f64> {
    (b > 0).then(|| a as f64 / b as f64)
}

fn burn_windows(p: &Policy, short: &Counts, long: &Counts) -> Value {
    let brief = short.burn(p.registry_success);
    let extended = long.burn(p.registry_success);
    let status = if short.eligible() < p.min_requests || long.eligible() < p.min_requests {
        "insufficient_data"
    } else if [brief, extended]
        .into_iter()
        .all(|f| f.is_some_and(|v| v >= p.burn_multiple))
    {
        "alert"
    } else {
        "below_threshold"
    };
    let window = |c: &Counts, minutes: i64| {
        json!({"minutes":minutes,"eligible":c.eligible(),
        "failed":c.eligible()-c.count("ok"),"multiple":c.burn(p.registry_success)})
    };
    json!({"status":status,"minimum_requests":p.min_requests,"threshold":p.burn_multiple,
        "short":window(short,p.short_minutes),"long":window(long,p.long_minutes)})
}

async fn measured(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<Value> {
    let p = &team.settings.objectives;
    let now: i64 = tx
        .query_one(
            "SELECT floor(extract(epoch FROM statement_timestamp())/60)::bigint",
            &[],
        )
        .await?
        .get(0);
    let rows = tx
        .query(
            "SELECT surface,outcome,upper_ms,sum(total)::bigint,
        coalesce(sum(total) FILTER(WHERE minute>$3::bigint-$4::bigint),0)::bigint,
        coalesce(sum(total) FILTER(WHERE minute>$3::bigint-$5::bigint),0)::bigint,
        min(minute),max(minute) FROM cp_objective_minutes
        WHERE scope=$1 AND profile=$2 AND minute>$3::bigint-$6::bigint AND minute<=$3
        GROUP BY surface,outcome,upper_ms",
            &[
                &scope,
                &profile(&team.settings),
                &now,
                &p.short_minutes,
                &p.long_minutes,
                &WINDOW,
            ],
        )
        .await?;
    let mut totals = BTreeMap::<String, Counts>::new();
    let mut short = Counts::default();
    let mut long = Counts::default();
    for row in rows {
        let name: &str = row.get(0);
        let class: &str = row.get(1);
        let add = |c: &mut Counts, index: usize| {
            c.add(
                class,
                row.get(2),
                p.target(name),
                row.get(index),
                row.get(6),
                row.get(7),
            )
        };
        add(totals.entry(name.into()).or_default(), 3);
        if matches!(name, "registry_read" | "registry_write") {
            add(totals.entry("registry".into()).or_default(), 3);
            add(&mut short, 4);
            add(&mut long, 5);
        }
    }
    let gap:Option<i64>=tx.query_opt(
        "SELECT floor(extract(epoch FROM last_loss))::bigint FROM cp_objective_gaps WHERE scope=$1 AND profile=$2
         AND last_loss BETWEEN statement_timestamp()-interval '30 days' AND statement_timestamp()",
        &[&scope,&profile(&team.settings)]).await?.map(|r|r.get(0));
    let mut output = json!({"as_of_minute_unix":now*60,"window_minutes":WINDOW,"last_export_gap":gap,
        "goals":{"registry_success":p.registry_success,"plan_success":p.plan_success,"capture_success":p.capture_success},
        "registry_burn":burn_windows(p,&short,&long)});
    for name in [
        "registry",
        "registry_read",
        "registry_write",
        "plan",
        "capture",
        "queue",
        "summary",
        "trace",
        "observation",
    ] {
        let destination = match name {
            "queue" => "queue_admission",
            "capture" => "capture_requests",
            other => other,
        };
        output[destination] = totals
            .entry(name.into())
            .or_default()
            .describe(p.target(name));
    }
    output["queue"] = queue_sli::report(team, tx, scope).await?;
    output["distribution"] = distribution::report(team, tx, scope).await?;
    Ok(output)
}

/// Run last in the read-only operations transaction. No optional query may
/// remove the team's existing operational counters if its schema is unavailable.
pub(in crate::team) async fn read(team: &Team, tx: &Transaction<'_>, scope: &str) -> Value {
    let mut metrics = match tokio::time::timeout(Duration::from_secs(3), async {
        tx.batch_execute("SET LOCAL lock_timeout='300ms'; SET LOCAL statement_timeout='1500ms'")
            .await?;
        measured(team, tx, scope).await
    })
    .await
    {
        Ok(Ok(v)) => v,
        _ => json!({"status":"unavailable"}),
    };
    let h = &team.reporter.health[scope];
    let dropped = h.dropped.load(Relaxed);
    let unconfirmed = h.unconfirmed.load(Relaxed);
    if metrics.get("status").is_none() {
        metrics["status"] = if h.recent_loss() || metrics["last_export_gap"].is_number() {
            json!("partial")
        } else {
            json!("observed")
        };
    }
    if metrics["status"] == "partial" && metrics["registry_burn"]["status"] != "alert" {
        metrics["registry_burn"]["status"] = json!("incomplete");
    }
    metrics["coverage"] = json!("observed_only");
    metrics["labels"] = labels(&team.settings);
    metrics["local_export"] =
        json!({"pending":h.pending.load(Relaxed),"dropped":dropped,"unconfirmed":unconfirmed});
    metrics
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn denominators_and_histogram_tails() {
        let mut c = Counts::default();
        assert_eq!(c.percentile(95), None);
        assert!(c.describe(150)["success_fraction"].is_null());
        for class in ["limited", "denied", "invalid", "conflict", "duplicate"] {
            c.add(class, 1, 150, 3, 10, 10);
        }
        assert_eq!(c.eligible(), 0);
        for class in ["overloaded", "error", "timeout", "interrupted"] {
            c.add(class, 1, 150, 1, 10, 10);
        }
        c.add("ok", 150, 150, 95, 10, 11);
        c.add("ok", 0, 150, 5, 11, 12);
        assert_eq!(c.eligible(), 104);
        assert_eq!(c.percentile(95), Some(150));
        assert_eq!(c.percentile(99), None);
        assert_eq!(c.on_time, 95);
    }

    #[test]
    fn require_both_burn_windows_and_traffic() {
        let p = Policy::default();
        let mut short = Counts::default();
        let mut long = Counts::default();
        short.add("error", 1, 150, 1, 0, 0);
        long.add("ok", 1, 150, 999, 0, 0);
        long.add("error", 1, 150, 1, 0, 0);
        assert_eq!(
            burn_windows(&p, &short, &long)["status"],
            "insufficient_data"
        );
        short.add("ok", 1, 150, 99, 0, 0);
        assert_eq!(burn_windows(&p, &short, &long)["status"], "below_threshold");
        long.add("error", 1, 150, 10, 0, 0);
        assert_eq!(burn_windows(&p, &short, &long)["status"], "alert");
    }

    #[test]
    fn exact_routes_and_failure_classes() {
        assert_eq!(surface(true, "platform/workflows/a/plans"), Some("plan"));
        assert_eq!(surface(true, "platform/workflows/a/foo/plans"), None);
        assert_eq!(surface(false, "operations"), None);
        assert_eq!(outcome(StatusCode::NOT_MODIFIED), "ok");
        assert_eq!(outcome(StatusCode::TOO_MANY_REQUESTS), "limited");
        assert_eq!(outcome(StatusCode::GATEWAY_TIMEOUT), "timeout");
        assert_eq!(outcome(StatusCode::SERVICE_UNAVAILABLE), "overloaded");
        assert_eq!(
            failure_class(&Ok((
                StatusCode::TOO_MANY_REQUESTS,
                json!({"code":"QUEUE_FULL"})
            )))
            .unwrap()
            .0,
            "overloaded"
        );
    }
}
