//! Enumerate paired arms on demand, revalidating every recovered worker report.
use super::*;
use contextplay_plan::registered::Decision;
use std::collections::VecDeque;

/// The last dimension varies fastest, as in the original nested expansion.
pub(super) struct Grid<'a> {
    axes: Vec<(Vec<String>, &'a [Value])>,
    size: usize,
}

impl<'a> Grid<'a> {
    pub(super) fn new(dimensions: &'a Value, cap: usize) -> Result<Self> {
        let dimensions = dimensions
            .as_array()
            .filter(|d| !d.is_empty() && d.len() <= 16)
            .ok_or_else(|| invalid("Supply between one and 16 dimensions"))?;
        let mut axes = Vec::new();
        let mut size = 1usize;
        for dimension in dimensions {
            let path = parse_pointer(required_str(dimension, "path")?)?;
            if axes.iter().any(|(other, _)| other == &path) {
                return Err(invalid("Matrix dimensions must be unique"));
            }
            let values = dimension["values"]
                .as_array()
                .filter(|v| !v.is_empty())
                .ok_or_else(|| invalid("Each dimension needs at least one value"))?;
            size = size
                .checked_mul(values.len())
                .filter(|n| *n <= cap)
                .ok_or_else(|| {
                    Error::new(
                        "BUDGET_EXCEEDED",
                        "Factorial matrix exceeds the configured trial limit",
                    )
                })?;
            if values.iter().map(digest).collect::<BTreeSet<_>>().len() != values.len() {
                return Err(invalid("Dimension values must be unique"));
            }
            axes.push((path, values.as_slice()));
        }
        Ok(Self { axes, size })
    }

    pub(super) fn len(&self) -> usize {
        self.size
    }

    fn context(&self, base: &Value, mut index: usize) -> Result<Value> {
        let mut context = base.clone();
        for (path, values) in self.axes.iter().rev() {
            set_dimension(&mut context, path, values[index % values.len()].clone())?;
            index /= values.len();
        }
        Ok(context)
    }
}

type Pair = [Result<Value>; 2];

pub(super) struct Cursor<'a, 'db> {
    store: &'a Store<'db>,
    study: &'a Study,
    decision: &'a Decision,
    grid: &'a Grid<'a>,
    id: &'a str,
    page: usize,
    build: Option<(String, String)>,
    chain: String,
    provider: bool,
    stopped: bool,
}

impl<'a, 'db> Cursor<'a, 'db> {
    pub(super) fn new(
        store: &'a Store<'db>,
        study: &'a Study,
        decision: &'a Decision,
        grid: &'a Grid<'a>,
        id: &'a str,
        input: &Value,
    ) -> Result<Self> {
        let mut build = None;
        let mut chain = String::new();
        if store.service.study_journal.is_some() {
            if !store.team || study.selection["_dispatch"].is_object() {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Only offline team studies may resume",
                ));
            }
            build = Some(release::evidence_build(store)?);
            chain = digest(&json!([
                "contextplay.study-pages.v1",
                id,
                store.actor,
                store.project,
                store.id,
                input,
                decision,
                build,
                runtime::planner_digest(),
                study.baseline,
                store.workflow["manifest"],
                store.service.config.platform.study_page_pairs,
                store.service.config.platform.study_checkpoint_bytes
            ]));
        }
        if build.is_some()
            && let Some(resolved) = study.selection.get("binding_resolution")
        {
            chain = digest(&json!([chain, runtime::binding::identity(resolved)]));
        }
        Ok(Self {
            store,
            study,
            decision,
            grid,
            id,
            page: 0,
            build,
            chain,
            provider: false,
            stopped: false,
        })
    }

    pub(super) fn provider_enabled(&self) -> bool {
        self.provider
    }

    fn check_build(&self) -> Result<()> {
        if runtime::remaining(self.store).is_zero() {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "Study exceeded the configured runtime limit",
            ));
        }
        if let Some(expected) = &self.build {
            crate::worker_auth::verify(&self.store.service.config.worker)?;
            if &release::evidence_build(self.store)? != expected {
                return Err(Error::new(
                    "INVALID_STUDY_CHECKPOINT",
                    "Study build changed during execution",
                ));
            }
        }
        Ok(())
    }

    pub(super) fn finish(self) -> Result<()> {
        self.check_build()?;
        if let Some(journal) = &self.store.service.study_journal {
            journal.finish(self.page)?;
            self.check_build()?;
        }
        Ok(())
    }

    /// Produce complete pairs across variant boundaries. Never prefetch the next split.
    pub(super) fn score_split(
        &mut self,
        dataset: &Value,
        cases: &[Value],
        indices: &[usize],
        describe: bool,
    ) -> Result<Vec<Value>> {
        let mut pending = VecDeque::new();
        let mut offset = 0;
        let mut scores = Vec::with_capacity(indices.len());
        let keep = dataset["split"] != "holdout";
        if self.build.is_some() {
            self.chain = digest(&json!([self.chain, dataset, indices]));
        }
        let study = self.study;
        let policy = &self.store.service.config.platform.evaluation;
        for &variant in indices {
            let pairing = statistics::Pairing::new(self.id, &dataset["id"], variant);
            let mut score = study.grade(
                || {
                    if self.stopped && pending.is_empty() {
                        return Ok(std::array::from_fn(|_| {
                            Err(Error::new("DISPATCH_BLOCKED", "Earlier dispatch failed"))
                        }));
                    }
                    if pending.is_empty() {
                        let runs = self.expand(dataset, cases, indices, offset)?;
                        offset += runs.len() / 2;
                        pending = self.execute(&runs)?;
                    }
                    pending
                        .pop_front()
                        .ok_or_else(|| Error::new("WORKER_ERROR", "Paired trial is incomplete"))
                },
                cases,
                keep,
                &pairing,
                policy,
            )?;
            if describe {
                let context = self.grid.context(&study.baseline["context"], variant)?;
                score["id"] = json!(format!("variant-{}", variant + 1));
                score["version"] = json!(version_id(
                    &self.store.workflow["discovery"]["workflow_digest"],
                    &context,
                    study.baseline["id"].as_str()
                ));
                score["context"] = context;
            }
            scores.push(score);
        }
        Ok(scores)
    }

    fn expand(
        &self,
        dataset: &Value,
        cases: &[Value],
        indices: &[usize],
        offset: usize,
    ) -> Result<Vec<Value>> {
        let per_variant = cases.len() * self.study.repeats;
        let end = (offset + self.store.service.config.platform.study_page_pairs)
            .min(per_variant * indices.len());
        let mut runs = Vec::with_capacity(2 * (end - offset));
        let mut size = self.store.workflow["manifest"].to_string().len() + 128;
        for i in offset..end {
            let variant = indices[i / per_variant];
            let case = &cases[(i % per_variant) / self.study.repeats];
            let repeat = i % self.study.repeats;
            let context = self
                .grid
                .context(&self.study.baseline["context"], variant)?;
            let pairing = statistics::Pairing::new(self.id, &dataset["id"], variant);
            let pair = self.pair(&context, case, repeat, &pairing);
            size += pair
                .iter()
                .map(|arm| arm.to_string().len() + 1)
                .sum::<usize>();
            // A single oversized pair can still span two transport batches, as before.
            if size >= runtime::MAX_REQUEST && !runs.is_empty() {
                break;
            }
            runs.extend(pair);
        }
        Ok(runs)
    }

    fn pair(
        &self,
        context: &Value,
        case: &Value,
        repeat: usize,
        pairing: &statistics::Pairing,
    ) -> [Value; 2] {
        let mut selected = self.study.selection.clone();
        if selected["scope"] != "workflow" && case["direct_upstream"].is_object() {
            selected["direct_upstream"] = case["direct_upstream"].clone();
        }
        let arm = |context| {
            runtime::payload(
                self.store,
                &selected,
                &case["input"],
                context,
                case.get("boundary"),
            )
        };
        let mut candidate = arm(context);
        let mut baseline = arm(&self.study.baseline["context"]);
        if selected["_dispatch"].is_object() {
            let pair = digest(&json!([case["id"], context, repeat]));
            for (job, name) in [(&mut candidate, "candidate"), (&mut baseline, "baseline")] {
                let mut label = selected["_dispatch"].clone();
                label["arm"] = json!(name);
                label["pair"] = json!(pair);
                job["_dispatch"] = label;
            }
        }
        if pairing.candidate_first(case, repeat) {
            [candidate, baseline]
        } else {
            [baseline, candidate]
        }
    }

    fn execute(&mut self, runs: &[Value]) -> Result<VecDeque<Pair>> {
        self.provider |= runs.iter().any(|run| run["allow_ollama"] != false);
        let binding = self.study.selection.get("binding_resolution");
        runtime::binding::check(self.store, &self.study.selection, binding)?;
        let journal = self.store.service.study_journal.as_deref();
        let previous = if let Some(journal) = journal {
            self.check_build()?;
            self.chain = digest(&json!([self.chain, self.page, runs]));
            journal.load(self.page, &self.chain)?
        } else {
            None
        };
        let resumed = previous.is_some();
        let reports = match previous {
            Some(reports) => {
                runtime::binding::check(self.store, &self.study.selection, binding)?;
                reports
            }
            None => runtime::matrix_batch(self.store, runs, binding)?,
        };
        let checked = runtime::check_matrix(self.store, self.decision, runs, &reports)?;
        if let Some(journal) = journal {
            // An ordinary failed trial can be scored. A supposedly successful but
            // unverifiable report must never enter or leave the trusted prefix.
            if checked
                .iter()
                .enumerate()
                .any(|(i, reply)| match reports[i]["ok"].as_bool() {
                    Some(true) => reply.is_err(),
                    Some(false) => !reports[i]["code"].is_string(),
                    None => true,
                })
            {
                return Err(Error::new(
                    "INVALID_STUDY_CHECKPOINT",
                    "Cannot verify study page evidence",
                ));
            }
            self.check_build()?;
            if !resumed {
                journal.save(self.page, &self.chain, &reports)?;
            }
            self.chain = digest(&json!([self.chain, reports]));
        }
        if self.study.selection["_dispatch"].is_object() && checked.iter().any(Result::is_err) {
            self.stopped = true;
        }
        self.page += 1;
        let mut iter = checked.into_iter();
        Ok(std::iter::from_fn(|| Some([iter.next()?, iter.next()?])).collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn random_access_preserves_nested_order_and_inherited_fields() {
        let dimensions = json!([
            {"path":"/a~1b/c/p","values":["A","B"]},
            {"path":"/a~1b/c/q","values":[1,2,3]}
        ]);
        let base = json!({"a/b":{"c":{"q":0,"extra":true}}});
        let grid = Grid::new(&dimensions, 6).unwrap();
        assert_eq!(grid.len(), 6);
        for (i, (p, q)) in [("A", 1), ("A", 2), ("A", 3), ("B", 1), ("B", 2), ("B", 3)]
            .into_iter()
            .enumerate()
        {
            assert_eq!(
                grid.context(&base, i).unwrap(),
                json!({"a/b":{"c":{"q":q,"p":p,"extra":true}}})
            );
        }
        assert_eq!(base["a/b"]["c"]["q"], 0);
        assert!(matches!(
            Grid::new(&dimensions, 5),
            Err(Error {
                code: "BUDGET_EXCEEDED",
                ..
            })
        ));
    }

    #[test]
    fn large_grid_index_and_checked_cardinality() {
        let dimensions = Value::Array(
            (0..16)
                .map(|i| {
                    json!({
                        "path":format!("/a/c/k{i}"),"values":(0..16).collect::<Vec<_>>()
                    })
                })
                .collect(),
        );
        assert!(matches!(
            Grid::new(&dimensions, usize::MAX),
            Err(Error {
                code: "BUDGET_EXCEEDED",
                ..
            })
        ));
        let subset = json!(&dimensions.as_array().unwrap()[..6]);
        let grid = Grid::new(&subset, 16_777_216).unwrap();
        let last = grid.context(&json!({}), grid.len() - 1).unwrap();
        assert_eq!(
            last,
            json!({"a":{"c":{"k0":15,"k1":15,"k2":15,"k3":15,"k4":15,"k5":15}}})
        );
    }

    #[test]
    fn reject_duplicate_values_and_duplicate_paths_before_expansion() {
        let dim = json!({"path":"/a/c/p","values":[1,2]});
        assert!(Grid::new(&json!([dim, dim]), 16).is_err());
        assert!(
            Grid::new(
                &json!([{"path":"/a/c/p","values":[{"a":1,"b":2},{"b":2,"a":1}]}]),
                16
            )
            .is_err()
        );
    }
}
