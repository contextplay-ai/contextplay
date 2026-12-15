//! Local and authenticated clients send identical versioned workflow envelopes.
use super::{PathBuf, Result, Value, ensure, json, read};
use clap::Subcommand;

#[derive(Subcommand)]
pub(super) enum Action {
    /// List the visible workflow registrations that depend on a shared component.
    ComponentImpact { component: String },
    /// Read the exact fragment source pinned to a workflow version.
    ComponentSource {
        workflow: String,
        version: String,
        component: String,
    },
    /// Preview a component edit, or save on one branch with the reviewed preview digest.
    ComponentRevision {
        workflow: String,
        component: String,
        /// Replacement fragment value in YAML or JSON, or - for stdin.
        file: PathBuf,
        /// Send the file as strict JSON text without a client-side parse.
        #[arg(long)]
        replacement_json: bool,
        #[arg(long)]
        branch: String,
        #[arg(long)]
        generation: u64,
        #[arg(long)]
        revision: String,
        /// Supplying a preview digest opts into saving the proposed revision.
        #[arg(long)]
        apply: Option<String>,
    },
    /// Show the registered catalog, one workflow, a collection or a record.
    Show {
        workflow: Option<String>,
        #[arg(requires = "workflow")]
        collection: Option<String>,
        #[arg(requires = "collection")]
        id: Option<String>,
    },
    /// Inspect a causal trace revision or a stable page of arrival metadata.
    Trace {
        workflow: String,
        run: Option<String>,
        #[arg(long, requires = "run")]
        revision: Option<u32>,
        #[arg(long, requires = "run")]
        fragments: bool,
        #[arg(long)]
        limit: Option<u32>,
        /// Opaque URL-safe base64. A cursor may start with a hyphen.
        #[arg(long, allow_hyphen_values = true)]
        cursor: Option<String>,
        #[arg(long, conflicts_with = "run")]
        binding: Option<String>,
        #[arg(long, conflicts_with = "run")]
        workflow_version: Option<String>,
        #[arg(long, conflicts_with = "run")]
        outcome: Option<String>,
        #[arg(long, conflicts_with = "run")]
        since: Option<u64>,
        #[arg(long, conflicts_with = "run")]
        until: Option<u64>,
    },
    /// Register a YAML manifest, optionally from an immutable local Git commit.
    Import {
        file: PathBuf,
        #[arg(long)]
        name: Option<String>,
        #[arg(long)]
        commit: Option<String>,
    },
    /// Create an independent branch from an immutable revision.
    Branch {
        workflow: String,
        name: String,
        version: String,
    },
    /// Save a complete map of context overrides as an immutable revision.
    Version {
        workflow: String,
        file: PathBuf,
        #[arg(long)]
        parent: Option<String>,
        #[arg(long, requires = "generation")]
        branch: Option<String>,
        #[arg(long, requires = "branch")]
        generation: Option<u64>,
    },
    /// Compare version or run IDs using structural JSON paths.
    Diff {
        workflow: String,
        before: String,
        after: String,
        #[arg(long)]
        runs: bool,
    },
    /// Plan without calling a model. Use --baseline for paired execution.
    Plan {
        workflow: String,
        candidate: String,
        #[arg(long,value_parser=["prompt","agent","downstream","workflow"])]
        scope: String,
        #[arg(long)]
        input: PathBuf,
        #[arg(long)]
        target: Option<String>,
        #[arg(long, requires = "target")]
        call: Option<String>,
        /// Select the current public name of a prompt instead of a target and call.
        #[arg(long, conflicts_with_all = ["target", "call"])]
        binding: Option<String>,
        /// Select a one-based occurrence in prompt scope. Later visits need a saved boundary.
        #[arg(long)]
        visit: Option<u8>,
        /// Apply candidate edits to one occurrence described by base, agent, call and visit.
        #[arg(long)]
        edit_scope: Option<PathBuf>,
        #[arg(long)]
        baseline: Option<String>,
        #[arg(long)]
        boundary_run: Option<String>,
        /// Temporary typed external outputs, excluded from the reusable version.
        #[arg(long, conflicts_with = "boundary_run")]
        direct_upstream: Option<PathBuf>,
        #[arg(long)]
        max_calls: Option<u64>,
    },
    /// Run an existing reviewed plan once, optionally using the PostgreSQL queue.
    Run {
        workflow: String,
        plan: String,
        /// Require the plan digest seen in the reviewed preview.
        #[arg(long)]
        expected_plan_digest: Option<String>,
        #[arg(long)]
        queue: bool,
    },
    /// Import an immutable dataset version with a declared split.
    Dataset { workflow: String, file: PathBuf },
    /// Evaluate a matrix. --check fails CI without passing release evidence.
    Experiment {
        workflow: String,
        file: PathBuf,
        #[arg(long)]
        optimize: bool,
        #[arg(long, conflicts_with = "queue")]
        check: bool,
        #[arg(long)]
        queue: bool,
    },
    /// Submit a review, signoff, follow-up, transition, merge or resolution file.
    Submit {
        workflow: String,
        #[arg(value_parser=["binding-renames","binding-archives","binding-decisions","revision-scan","revision-collect","reviews","signoffs","exceptions","exception-decisions","followups","transitions","resolve","merge","revoke","telemetry","observations","events:batch"])]
        resource: String,
        file: PathBuf,
    },
}

fn decode(source: &str) -> Result<Value> {
    Ok(contextplay::decode_platform_document(source.as_bytes())?)
}

fn id(key: &str) -> Result<&str> {
    ensure!(
        !key.is_empty()
            && !matches!(key, "." | "..")
            && key
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-' | b'_')),
        "Invalid platform identifier"
    );
    Ok(key)
}

fn source(path: &std::path::Path, commit: Option<&str>) -> Result<(Value, Option<Value>)> {
    let Some(commit) = commit else {
        return Ok((decode(&read(path)?)?, None));
    };
    ensure!(
        (commit.len() == 40 || commit.len() == 64) && commit.bytes().all(|c| c.is_ascii_hexdigit()),
        "Supply a full Git commit ID"
    );
    ensure!(
        path.components()
            .all(|part| matches!(part, std::path::Component::Normal(_))),
        "Use a repository-relative manifest path"
    );
    let filename = path
        .to_str()
        .ok_or_else(|| anyhow::anyhow!("Use a UTF-8 repository path"))?;
    let git = |args: &[&str]| -> Result<String> {
        let output = std::process::Command::new("git")
            .arg("--no-replace-objects")
            .args(args)
            .env("GIT_NO_LAZY_FETCH", "1")
            .output()?;
        ensure!(
            output.status.success(),
            "Unable to read a committed workflow from the local Git repository"
        );
        Ok(String::from_utf8(output.stdout)?)
    };
    ensure!(
        git(&["cat-file", "-t", commit])?.trim() == "commit",
        "The selected Git object is not a commit"
    );
    let object = format!("{commit}:{filename}");
    let file = git(&["cat-file", "blob", &object])?;
    Ok((
        decode(&file)?,
        Some(json!({"kind":"git","commit":commit,"path":filename})),
    ))
}

impl Action {
    pub(super) fn request(&self) -> Result<(String, Option<Value>)> {
        let base = "platform/workflows";
        let (workflow, resource, mut body, queue) = match self {
            Self::ComponentImpact { component } => {
                return Ok((
                    format!("platform/components/{}/impact", id(component)?),
                    None,
                ));
            }
            Self::ComponentSource {
                workflow,
                version,
                component,
            } => {
                return Ok((
                    format!(
                        "{base}/{}/component-sources/{}/{}",
                        id(workflow)?,
                        id(version)?,
                        id(component)?
                    ),
                    None,
                ));
            }
            Self::ComponentRevision {
                workflow,
                component,
                file,
                replacement_json,
                branch,
                generation,
                revision,
                apply,
            } => {
                let mut proposal = json!({
                    "component": id(component)?,
                    "branch": id(branch)?,
                    "expected_generation": generation,
                    "expected_revision": revision,
                    "preview": apply.is_none(),
                });
                let text = read(file)?;
                if *replacement_json {
                    proposal["replacement_json"] = json!(text);
                } else {
                    proposal["replacement"] = decode(&text)?;
                }
                if let Some(digest) = apply {
                    proposal["expected_preview"] = json!(digest);
                }
                (workflow, "component-revisions", proposal, false)
            }
            Self::Show {
                workflow,
                collection,
                id: record,
            } => {
                let mut url = base.to_owned();
                for item in [workflow, collection, record].into_iter().flatten() {
                    url.push('/');
                    url.push_str(id(item)?);
                }
                return Ok((url, None));
            }
            Self::Trace {
                workflow,
                run,
                revision,
                fragments,
                limit,
                cursor,
                binding,
                workflow_version,
                outcome,
                since,
                until,
            } => {
                let resource = if *fragments { "fragments" } else { "traces" };
                let mut query = reqwest::Url::parse("http://localhost/")?;
                for (name, value) in [
                    ("run", run.clone()),
                    ("binding", binding.clone()),
                    ("workflow_version", workflow_version.clone()),
                    ("outcome", outcome.clone()),
                    ("since", since.map(|v| v.to_string())),
                    ("until", until.map(|v| v.to_string())),
                    ("revision", revision.map(|v| v.to_string())),
                    ("limit", limit.map(|v| v.to_string())),
                    ("cursor", cursor.clone()),
                ] {
                    if let Some(value) = value {
                        query.query_pairs_mut().append_pair(name, &value);
                    }
                }
                return Ok((
                    format!(
                        "{base}/{}/{resource}?{}",
                        id(workflow)?,
                        query.query().unwrap_or_default()
                    ),
                    None,
                ));
            }
            Self::Import { file, name, commit } => {
                let (manifest, origin) = source(file, commit.as_deref())?;
                let mut body = json!({"id":manifest["id"],"name":name,"manifest":manifest});
                if let Some(origin) = origin {
                    body["origin"] = origin;
                }
                return Ok((base.into(), Some(body)));
            }
            Self::Branch {
                workflow,
                name,
                version,
            } => (
                workflow,
                "branches",
                json!({"name":name,"version":version}),
                false,
            ),
            Self::Version {
                workflow,
                file,
                parent,
                branch,
                generation,
            } => (
                workflow,
                "versions",
                json!({"context":decode(&read(file)?)?,"parent_version":parent,"branch":branch,"expected_generation":generation}),
                false,
            ),
            Self::Diff {
                workflow,
                before,
                after,
                runs,
            } => (
                workflow,
                "diff",
                json!({"before":before,"after":after,"resource":if *runs{"runs"}else{"versions"}}),
                false,
            ),
            Self::Plan {
                workflow,
                candidate,
                scope,
                input,
                target,
                call,
                binding,
                visit,
                edit_scope,
                baseline,
                boundary_run,
                direct_upstream,
                max_calls,
            } => {
                ensure!(
                    visit.is_none() || binding.is_some() || call.is_some(),
                    "Supply --call or --binding with --visit"
                );
                ensure!(
                    binding.is_none() || scope == "prompt",
                    "Public binding names require prompt scope"
                );
                (
                    workflow,
                    "plans",
                    json!({"candidate":candidate,"scope":scope,"input":decode(&read(input)?)?,"target":target,"call":call,"binding":binding,"visit":visit,"baseline":baseline,"boundary_run":boundary_run,
                    "edit_scope":edit_scope.as_deref().map(|path|read(path).and_then(|s|decode(&s)).and_then(|value|{
                        ensure!(value.is_object(),"Visit edit must be an object"); Ok(value)
                    })).transpose()?,
                    "direct_upstream":direct_upstream.as_deref().map(|path|read(path).and_then(|s|decode(&s))).transpose()?,"max_calls":max_calls}),
                    false,
                )
            }
            Self::Run {
                workflow,
                plan,
                expected_plan_digest,
                queue,
            } => (
                workflow,
                "runs",
                json!({"plan":plan,"expected_plan_digest":expected_plan_digest}),
                *queue,
            ),
            Self::Dataset { workflow, file } => {
                (workflow, "datasets", decode(&read(file)?)?, false)
            }
            Self::Experiment {
                workflow,
                file,
                optimize,
                queue,
                ..
            } => (
                workflow,
                if *optimize { "optimize" } else { "experiments" },
                decode(&read(file)?)?,
                *queue,
            ),
            Self::Submit {
                workflow,
                resource,
                file,
            } => (workflow, resource.as_str(), decode(&read(file)?)?, false),
        };
        if matches!(
            self,
            Self::Plan { .. } | Self::Run { .. } | Self::Version { .. }
        ) {
            body.as_object_mut()
                .expect("constructed object")
                .retain(|_, value| !value.is_null());
        }
        let path = format!("{base}/{}", id(workflow)?);
        Ok(if queue {
            (
                format!("{path}/jobs"),
                Some(json!({"operation":resource,"request":body})),
            )
        } else {
            (format!("{path}/{resource}"), Some(body))
        })
    }

    pub(super) fn passed(&self, result: &Value) -> bool {
        match self {
            Self::Experiment { check: true, .. } => {
                result["status"] == "completed" && result["evidence"]["digest"].is_string()
            }
            Self::Run { queue: false, .. } => {
                result["status"] == "completed" && result["candidate"]["status"] == "success"
            }
            _ => true,
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Args, Command};
    use clap::Parser;

    #[test]
    fn trace_accepts_hyphen_prefixed_page_cursors() {
        for cursor in ["-g_123", "--aBc_0"] {
            let args = Args::try_parse_from([
                "contextplay",
                "platform",
                "trace",
                "research",
                "run/0",
                "--fragments",
                "--cursor",
                cursor,
                "--limit",
                "2",
            ])
            .unwrap();
            let Command::Platform(action) = args.command else {
                panic!("expected platform command");
            };
            let (url, body) = action.request().unwrap();
            assert_eq!(
                url,
                format!(
                    "platform/workflows/research/fragments?run=run%2F0&limit=2&cursor={cursor}"
                )
            );
            assert!(body.is_none());
        }
    }
}
