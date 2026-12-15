//! Deterministic pairing and bounded cluster bootstrap for declared source groups.

use super::*;

pub(in crate::platform) const ORDER_METHOD: &str = "sha256-paired-order-v1";
pub(super) const METHOD: &str = "source-group-percentile-bootstrap-v1";
const RESAMPLES: usize = 4096;
const MAXIMUM_GROUPS: usize = 1024;
const CONFIDENCE: f64 = 0.95;
const LOWER_INDEX: usize = (RESAMPLES - 1) / 20;

pub(super) struct Pairing(String);

impl Pairing {
    pub(super) fn new(study: &str, dataset: &Value, variant: usize) -> Self {
        Self(digest(&json!([ORDER_METHOD, study, dataset, variant])))
    }

    pub(super) fn candidate_first(&self, case: &Value, repeat: usize) -> bool {
        let word = seed_word(&digest(&json!([self.0, case["id"], repeat])));
        word & 1 == 1
    }

    fn bootstrap_seed(&self) -> String {
        digest(&json!([METHOD, self.0]))
    }
}

fn seed_word(digest: &str) -> u64 {
    u64::from_str_radix(&digest[..16], 16).expect("canonical SHA-256 digest")
}

#[derive(Default)]
pub(super) struct PairedQuality {
    groups: BTreeMap<String, Vec<f64>>,
    cases: usize,
    scored_cases: usize,
    incomplete_cases: usize,
    unlabeled_cases: usize,
    ungrouped_cases: usize,
}

impl PairedQuality {
    pub(super) fn record(&mut self, case: &Value, deltas: &[f64], repeats: usize) {
        self.cases += 1;
        let group = case["group"].as_str();
        self.ungrouped_cases += usize::from(group.is_none());
        let labeled = case["checks"]
            .as_array()
            .is_some_and(|checks| !checks.is_empty());
        self.unlabeled_cases += usize::from(!labeled);
        if !labeled {
            return;
        }
        if deltas.len() != repeats {
            self.incomplete_cases += 1;
            return;
        }
        self.scored_cases += 1;
        if let Some(group) = group {
            self.groups
                .entry(group.to_owned())
                .or_default()
                .push(mean(deltas));
        }
    }

    pub(super) fn all_scored(&self) -> bool {
        self.cases > 0 && self.scored_cases == self.cases
    }

    pub(super) fn report(
        &self,
        pairing: &Pairing,
        policy: &crate::core::EvaluationPolicy,
    ) -> Value {
        let seed = pairing.bootstrap_seed();
        let independent_groups = self.groups.len();
        let grouped_cases = self.groups.values().map(Vec::len).sum::<usize>();
        let unavailable = if self.unlabeled_cases > 0 {
            Some("UNLABELED_CASES")
        } else if self.incomplete_cases > 0 {
            Some("INCOMPLETE_PAIRED_CASES")
        } else if self.ungrouped_cases > 0 {
            Some("MISSING_SOURCE_GROUPS")
        } else if independent_groups > MAXIMUM_GROUPS {
            Some("SOURCE_GROUP_LIMIT")
        } else if independent_groups < policy.min_paired_quality_groups {
            Some("INSUFFICIENT_SOURCE_GROUPS")
        } else {
            None
        };
        let (estimate, lower) = if unavailable.is_none() {
            let group_means = self
                .groups
                .values()
                .map(|cases| mean(cases))
                .collect::<Vec<_>>();
            (
                Some(mean(&group_means)),
                Some(lower_bound(&group_means, seed_word(&seed))),
            )
        } else {
            (None, None)
        };
        let floor = policy.min_paired_quality_lower_bound;
        let passes = floor.map(|floor| lower.is_some_and(|lower| lower > floor));
        json!({
            "method":METHOD,"seed":seed,"confidence":CONFIDENCE,"resamples":RESAMPLES,
            "independent_groups":independent_groups,"minimum_groups":policy.min_paired_quality_groups,"maximum_groups":MAXIMUM_GROUPS,
            "case_count":self.cases,"scored_cases":self.scored_cases,"grouped_cases":grouped_cases,
            "unlabeled_cases":self.unlabeled_cases,"incomplete_cases":self.incomplete_cases,
            "ungrouped_cases":self.ungrouped_cases,"estimate":estimate,"lower_bound":lower,
            "floor":floor,"passes":passes,"unavailable_reason":unavailable,
        })
    }
}

fn lower_bound(group_means: &[f64], mut state: u64) -> f64 {
    let mut estimates = Vec::with_capacity(RESAMPLES);
    for _ in 0..RESAMPLES {
        let estimate = (0..group_means.len())
            .map(|_| group_means[random_index(&mut state, group_means.len())])
            .sum::<f64>()
            / group_means.len() as f64;
        estimates.push(estimate);
    }
    estimates.select_nth_unstable_by(LOWER_INDEX, f64::total_cmp);
    estimates[LOWER_INDEX]
}

fn random_index(state: &mut u64, count: usize) -> usize {
    // SplitMix64 followed by rejection sampling avoids modulo bias.
    let count = count as u64;
    let cutoff = count.wrapping_neg() % count;
    loop {
        *state = state.wrapping_add(0x9e3779b97f4a7c15);
        let mut word = *state;
        word = (word ^ (word >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        word = (word ^ (word >> 27)).wrapping_mul(0x94d049bb133111eb);
        word ^= word >> 31;
        if word >= cutoff {
            return (word % count) as usize;
        }
    }
}

pub(in crate::platform) fn satisfies_floor(
    report: &Value,
    policy: &crate::core::EvaluationPolicy,
) -> bool {
    let Some(floor) = policy.min_paired_quality_lower_bound else {
        return true;
    };
    report["method"] == METHOD
        && report["resamples"] == RESAMPLES
        && report["confidence"] == CONFIDENCE
        && report["floor"].as_f64() == Some(floor)
        && report["minimum_groups"] == policy.min_paired_quality_groups
        && report["maximum_groups"] == MAXIMUM_GROUPS
        && report["independent_groups"].as_u64().is_some_and(|count| {
            (policy.min_paired_quality_groups as u64..=MAXIMUM_GROUPS as u64).contains(&count)
                && report["case_count"]
                    .as_u64()
                    .is_some_and(|cases| cases >= count)
        })
        && report["case_count"] == report["grouped_cases"]
        && report["case_count"] == report["scored_cases"]
        && report["unlabeled_cases"] == 0
        && report["incomplete_cases"] == 0
        && report["ungrouped_cases"] == 0
        && report["unavailable_reason"].is_null()
        && report["lower_bound"]
            .as_f64()
            .is_some_and(|bound| bound > floor && bound <= 1.0)
        && report["passes"] == true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pair_order_replays_from_seed_and_varies_across_cases_and_repeats() {
        let case = |id| json!({"id":id});
        let orders = |seed| {
            let pairing = Pairing::new(seed, &json!("development"), 0);
            (0..8)
                .flat_map(|id| {
                    let case = case(id);
                    (0..4).map(move |repeat| (case.clone(), repeat))
                })
                .map(|(case, repeat)| pairing.candidate_first(&case, repeat))
                .collect::<Vec<_>>()
        };
        assert_eq!(orders("study-a"), orders("study-a"));
        assert_ne!(orders("study-a"), orders("study-b"));
        let order = orders("study-a");
        assert!(order.windows(2).any(|pair| pair == [true, true]));
        assert!(order.windows(2).any(|pair| pair == [false, false]));
    }

    #[test]
    fn missing_labels_and_incomplete_repeats_are_independently_reported() {
        let pairing = Pairing::new("unit", &json!("holdout"), 0);
        let policy = crate::core::EvaluationPolicy {
            min_paired_quality_groups: 2,
            min_paired_quality_lower_bound: Some(-0.1),
            ..Default::default()
        };
        let mut report = PairedQuality::default();
        report.record(&json!({"group":"a","checks":[{}]}), &[1.0, 0.0], 3);
        report.record(&json!({"group":"b","checks":[{}]}), &[1.0, 0.0, -1.0], 3);
        let sparse = report.report(&pairing, &policy);
        assert_eq!(sparse["scored_cases"], 1);
        assert_eq!(sparse["incomplete_cases"], 1);
        assert_eq!(sparse["unavailable_reason"], "INCOMPLETE_PAIRED_CASES");
        assert!(sparse["lower_bound"].is_null());
        report.record(&json!({"group":"a","checks":[]}), &[], 3);
        let missing = report.report(&pairing, &policy);
        assert_eq!(missing["unlabeled_cases"], 1);
        assert_eq!(missing["incomplete_cases"], 1);
        assert_eq!(missing["unavailable_reason"], "UNLABELED_CASES");
        assert!(!satisfies_floor(&missing, &policy));
    }
}
