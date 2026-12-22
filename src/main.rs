//! One JSON contract for the embedded lab, the web app and remote clients.
mod init;
mod platform_cli;
mod team;

use anyhow::{Context, Result, bail, ensure};
use axum::{
    Router,
    body::{Body, to_bytes},
    http::{HeaderValue, Request, StatusCode, header, uri::Authority},
    middleware::{self, Next},
    response::{IntoResponse, Response},
};
use clap::{Parser, Subcommand, ValueEnum};
use contextplay::{Config, Service};
use serde_json::{Value, json};
use std::{
    fs,
    io::Read,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    process::ExitCode,
};
use tower::ServiceExt;
use uuid::Uuid;

#[derive(Parser)]
#[command(
    version,
    about = "ContextPlay · inspect and test a prompt or an entire workflow"
)]
struct Args {
    #[arg(long, env = "CONTEXTPLAY_CONFIG", default_value = "config.yaml")]
    config: PathBuf,
    /// Call a running server. Authentication reads CONTEXTPLAY_TOKEN.
    #[arg(long, env = "CONTEXTPLAY_URL")]
    remote: Option<String>,
    /// Route a client operation using a signed workspace directory and local endpoints.
    #[arg(long, conflicts_with = "remote")]
    routing: Option<PathBuf>,
    /// Reuse a key when retrying the same mutation.
    #[arg(long)]
    key: Option<String>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Clone, Copy, ValueEnum)]
enum Scope {
    Inspect,
    Call,
    Prompt,
    Workflow,
    Rebuild,
    Node,
    Branch,
}

#[derive(Subcommand)]
enum Command {
    /// Create an offline starter workspace in the empty current directory.
    Init,
    /// Discover workflows, preview runs, compare contexts and manage a release.
    #[command(subcommand)]
    Platform(platform_cli::Action),
    /// Start the HTTP API and built web workbench.
    Serve {
        #[arg(long)]
        listen: Option<SocketAddr>,
        /// Enable authenticated team mode with PostgreSQL.
        #[arg(long)]
        team: Option<PathBuf>,
    },
    /// Accept authenticated team capture batches on an isolated listener.
    Collect {
        #[arg(long)]
        team: PathBuf,
        #[arg(long, default_value = "127.0.0.1:8418")]
        listen: SocketAddr,
    },
    /// Install signed placement records on the authoritative team database.
    Placement {
        #[arg(long)]
        team: PathBuf,
    },
    /// Claim and process queued team experiments.
    Worker {
        #[arg(long)]
        team: PathBuf,
        #[arg(long)]
        once: bool,
    },
    /// Inspect the complete local project.
    Workspace,
    /// List captured invocations, optionally filtering run, binding, visit or attempt.
    Calls {
        #[arg(long)]
        run: Option<String>,
        #[arg(long)]
        path: Option<String>,
        #[arg(long)]
        visit: Option<u64>,
        #[arg(long)]
        attempt: Option<u64>,
    },
    /// Execute one draft. Use --dry-run to see the plan without inference.
    #[command(alias = "run")]
    Replay {
        invocation: Option<String>,
        #[arg(long, alias = "scope", value_enum, default_value = "prompt")]
        mode: Scope,
        #[arg(long, conflicts_with = "file")]
        prompt: Option<String>,
        #[arg(long)]
        file: Option<PathBuf>,
        #[arg(long)]
        entry: Option<PathBuf>,
        /// Edit one occurrence of the title binding in workflow mode.
        #[arg(long)]
        target_visit: Option<usize>,
        /// Direct title inputs as a JSON/YAML file. No trace is required.
        #[arg(long, conflicts_with = "invocation")]
        inputs: Option<PathBuf>,
        #[arg(long,conflicts_with_all=["prompt","file","include_audience"])]
        draft: Option<String>,
        #[arg(long)]
        compare: bool,
        #[arg(long)]
        dry_run: bool,
        /// Require an unchanged plan from a prior --dry-run.
        #[arg(long, conflicts_with = "dry_run")]
        expected_plan_digest: Option<String>,
        /// Require the original title instruction to match this SHA-256 slot hash.
        #[arg(long)]
        expected_slot_hash: Option<String>,
        #[arg(long)]
        include_audience: Option<bool>,
    },
    /// Save a reusable title edit.
    Draft {
        #[arg(long, conflicts_with = "file")]
        instruction: Option<String>,
        #[arg(long)]
        file: Option<PathBuf>,
        #[arg(long)]
        include_audience: Option<bool>,
    },
    /// Lock a previously saved draft.
    Version { draft: String },
    /// Evaluate the development grid.
    Search {
        #[arg(long)]
        dataset: Option<String>,
    },
    /// Save a labeled regression case into a development dataset.
    Case {
        invocation: String,
        #[arg(long)]
        dataset: String,
        #[arg(long)]
        label: Option<String>,
    },
    /// Score the candidate on a dataset and produce evidence.
    Evaluate {
        #[arg(long)]
        dataset: Option<String>,
        #[arg(long)]
        compare: bool,
        #[arg(long,conflicts_with_all=["prompt","include_audience"])]
        revision: Option<String>,
        #[arg(long)]
        prompt: Option<String>,
        #[arg(long)]
        include_audience: Option<bool>,
        #[arg(long)]
        check: bool,
    },
    /// Move the current channel using immutable evidence.
    Promote {
        revision: String,
        #[arg(long)]
        evidence: String,
        #[arg(long)]
        generation: u64,
    },
    /// Restore the immediately previous revision as a new generation.
    Rollback {
        #[arg(long)]
        generation: u64,
    },
    /// Call a project endpoint. Supply a JSON/YAML file or '-' to POST, omit for GET.
    Api {
        endpoint: String,
        file: Option<PathBuf>,
    },
}

fn read(path: &Path) -> Result<String> {
    if path == Path::new("-") {
        let mut data = String::new();
        std::io::stdin().read_to_string(&mut data)?;
        Ok(data)
    } else {
        Ok(fs::read_to_string(path)?)
    }
}

/// Whether a run ID can be a path segment on the local and the team route.
fn addressable(run: &str) -> bool {
    !matches!(run, "" | "." | "..")
        && run
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "-_:.@".contains(c))
}

/// Whether a local command can start the Python worker, directly or through a project route.
fn uses_worker(cmd: &Command) -> bool {
    match cmd {
        Command::Workspace
        | Command::Calls { .. }
        | Command::Draft { .. }
        | Command::Version { .. }
        | Command::Case { .. } => false,
        Command::Replay { mode, .. } => {
            matches!(mode, Scope::Workflow | Scope::Node | Scope::Branch)
        }
        Command::Api { endpoint, file } => file.is_some() || endpoint.starts_with("platform/"),
        _ => true,
    }
}

fn build_request(cmd: &Command) -> Result<(String, Option<Value>)> {
    let (path, mut body) = match cmd {
        Command::Platform(action) => return action.request(),
        Command::Calls { run: Some(run), .. } if addressable(run) => {
            return Ok((format!("runs/{run}/calls"), None));
        }
        Command::Workspace | Command::Calls { .. } => ("workspace", None),
        Command::Replay {
            invocation,
            mode,
            prompt,
            file,
            entry,
            target_visit,
            inputs,
            draft,
            compare,
            dry_run,
            expected_plan_digest,
            expected_slot_hash,
            include_audience,
        } => {
            let scope = mode.to_possible_value().unwrap();
            let workflow = matches!(mode, Scope::Workflow);
            ensure!(
                !workflow || (invocation.is_none() && inputs.is_none()),
                "A fresh workflow takes --entry"
            );
            ensure!(
                workflow || entry.is_none(),
                "--entry requires --mode workflow"
            );
            let mut input = json!({
                "scope":scope.get_name(),"compare":compare,"include_audience":include_audience,
                "draft_id":draft,"invocation_id":invocation,"instruction":prompt,
                "expected_plan_digest":expected_plan_digest,"expected_slot_hash":expected_slot_hash,
                "target_visit":target_visit,
            });
            if let Some(p) = file {
                input["instruction"] = json!(read(p)?.trim_end_matches(['\r', '\n']));
            }
            if let Some(p) = entry {
                input["entry"] = serde_yaml::from_str(&read(p)?)?;
            }
            if let Some(p) = inputs {
                input["inputs"] = serde_yaml::from_str(&read(p)?)?;
            }
            (
                if *dry_run {
                    "replays:plan"
                } else {
                    "experiments"
                },
                Some(input),
            )
        }
        Command::Draft {
            instruction,
            file,
            include_audience,
        } => {
            let mut input = json!({"instruction":instruction,"include_audience":include_audience});
            if let Some(p) = file {
                input["instruction"] = json!(read(p)?.trim_end_matches(['\r', '\n']));
            }
            ("drafts", Some(input))
        }
        Command::Version { draft } => ("versions", Some(json!({"draft_id":draft}))),
        Command::Search { dataset } => ("search", Some(json!({"dataset_id":dataset}))),
        Command::Case {
            invocation,
            dataset,
            label,
        } => (
            "cases",
            Some(json!({"invocation_id":invocation,"dataset_id":dataset,"label":label})),
        ),
        Command::Evaluate {
            dataset,
            prompt,
            include_audience,
            compare,
            revision,
            ..
        } => (
            "evaluations",
            Some(
                json!({"dataset_id":dataset,"instruction":prompt,"include_audience":include_audience,"compare":compare,"revision":revision}),
            ),
        ),
        Command::Promote {
            revision,
            evidence,
            generation,
        } => (
            "channels/production/transitions",
            Some(
                json!({"action":"promote","revision":revision,"evidence_id":evidence,"expected_generation":generation}),
            ),
        ),
        Command::Rollback { generation } => (
            "channels/production/transitions",
            Some(json!({"action":"rollback","expected_generation":generation})),
        ),
        Command::Api { endpoint, file } => {
            ensure!(
                !endpoint.contains("..") && !endpoint.starts_with('/'),
                "Use a project-relative endpoint"
            );
            return Ok((
                endpoint.clone(),
                file.as_deref()
                    .map(|p| Ok::<Value, anyhow::Error>(serde_yaml::from_str(&read(p)?)?))
                    .transpose()?,
            ));
        }
        _ => unreachable!(),
    };
    if let Some(Value::Object(map)) = &mut body {
        map.retain(|_, v| !v.is_null());
    }
    Ok((path.into(), body))
}

/// Keep the status and text of a non-JSON rejection, such as a body limit or query error.
fn response_json(status: reqwest::StatusCode, bytes: &[u8]) -> Result<Value> {
    match serde_json::from_slice(bytes) {
        Ok(value) => Ok(value),
        Err(_) if !status.is_success() => Ok(json!({
            "code":"HTTP_ERROR","status":status.as_u16(),
            "message":String::from_utf8_lossy(bytes).chars().take(4096).collect::<String>(),
        })),
        Err(error) => Err(error).context("Expected a JSON project response"),
    }
}

/// Refuse a name that DNS rebinding could point at the unauthenticated loopback listener.
async fn require_loopback_host(request: Request<Body>, next: Next) -> Response {
    let host = request.uri().authority().cloned().or_else(|| {
        let value = request.headers().get(header::HOST)?.to_str().ok()?;
        value.parse::<Authority>().ok()
    });
    let local = host.is_some_and(|authority| {
        let name = authority.host().trim_matches(['[', ']']);
        name.eq_ignore_ascii_case("localhost")
            || name.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())
    });
    if local {
        return next.run(request).await;
    }
    let mut response = contextplay::Error {
        code: "HOST_DENIED",
        message: "Open the local server as localhost or its loopback address".into(),
    }
    .into_response();
    *response.status_mut() = StatusCode::FORBIDDEN;
    response
}

/// The policy source for an endpoint: its origin, or its scheme when a policy cannot name the host.
fn connect_source(endpoint: &reqwest::Url) -> String {
    // A policy source cannot hold an IPv6 literal, underscore or separator, and not every browser takes a trailing dot.
    let nameable = endpoint.host_str().is_some_and(|host| {
        host.split('.').all(|label| {
            !label.is_empty() && label.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
        })
    });
    if nameable {
        endpoint.origin().ascii_serialization()
    } else {
        format!("{}:", endpoint.scheme())
    }
}

/// Limit workbench pages to their own origin and the registered sign-in token endpoint.
async fn with_page_policy(app: Router) -> Result<Router> {
    let request = Request::builder()
        .uri("/v1/auth/config")
        .body(Body::empty())?;
    let response = app.clone().oneshot(request).await?;
    let body = to_bytes(response.into_body(), 1024 * 1024).await?;
    let config: Value = serde_json::from_slice(&body)?;
    let issuer = match config["browser"]["token_endpoint"].as_str() {
        Some(endpoint) => format!(" {}", connect_source(&reqwest::Url::parse(endpoint)?)),
        None => String::new(),
    };
    // The workflow graph sets its column count in a style attribute.
    let policy = HeaderValue::from_str(&format!(
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; \
         font-src 'self'; connect-src 'self'{issuer}; form-action 'self'; base-uri 'none'; \
         frame-ancestors 'none'"
    ))?;
    Ok(
        app.layer(middleware::map_response(move |mut response: Response| {
            // The sign-in callback already sends a stricter policy.
            response
                .headers_mut()
                .entry(header::CONTENT_SECURITY_POLICY)
                .or_insert_with(|| policy.clone());
            std::future::ready(response)
        })),
    )
}

async fn run(args: Args) -> Result<bool> {
    if matches!(args.command, Command::Init) {
        init::create()?;
        println!(
            "{}",
            json!({
                "status": "initialized",
                "config": "config.yaml",
                "worker": format!("contextplay[worker]=={}", env!("CARGO_PKG_VERSION")),
            })
        );
        return Ok(true);
    }
    let mut cfg = Config::load(&args.config)?;
    if args.remote.is_none() && args.routing.is_none() && uses_worker(&args.command) {
        init::resolve_worker(&mut cfg)?;
    }
    if args.routing.is_some() {
        ensure!(
            !matches!(
                &args.command,
                Command::Collect { .. }
                    | Command::Serve { .. }
                    | Command::Placement { .. }
                    | Command::Worker { .. }
            ),
            "Routing is for client operations only"
        );
    }
    match &args.command {
        Command::Serve { listen, team } => {
            ensure!(
                args.remote.is_none(),
                "Unset CONTEXTPLAY_URL to serve locally"
            );
            let address = match listen {
                Some(addr) => *addr,
                None => cfg.listen.parse()?,
            };
            let app = match team {
                Some(path) => team::router(cfg, path, false).await?,
                None => {
                    ensure!(
                        address.ip().is_loopback(),
                        "Unauthenticated local mode requires a loopback address"
                    );
                    contextplay::router(Service::open(cfg)?)
                        .layer(middleware::from_fn(require_loopback_host))
                }
            };
            let app = with_page_policy(app).await?;
            let socket = tokio::net::TcpListener::bind(address).await?;
            eprintln!("ContextPlay at http://{}", socket.local_addr()?);
            axum::serve(socket, app).await?;
            return Ok(true);
        }
        Command::Collect { team, listen } => {
            ensure!(
                args.remote.is_none(),
                "Unset CONTEXTPLAY_URL to collect locally"
            );
            let socket = tokio::net::TcpListener::bind(listen).await?;
            let app = team::router(cfg, team, true).await?;
            eprintln!("ContextPlay collector at http://{}", socket.local_addr()?);
            axum::serve(socket, app).await?;
            return Ok(true);
        }
        Command::Placement { team } => {
            ensure!(
                args.remote.is_none(),
                "Placement requires direct operator access"
            );
            let summary = team::install_placement(cfg, team).await?;
            println!("{}", serde_json::to_string_pretty(&summary)?);
            return Ok(true);
        }
        Command::Worker { team, once } => {
            team::worker(cfg, team, *once).await?;
            return Ok(true);
        }
        _ => {}
    }
    let (path, body) = build_request(&args.command)?;
    let url = format!("/v1/projects/{}/{path}", cfg.project);
    let key = args.key.unwrap_or_else(|| Uuid::new_v4().to_string());
    let generation = body
        .as_ref()
        .and_then(|v| v["expected_generation"].as_u64());
    let routed = if let Some(file) = args.routing {
        Some(team::resolve_route(&file, &cfg.project, body.is_some(), &path).await?)
    } else {
        None
    };
    let endpoint = routed.as_ref().map(|r| r.0.clone()).or(args.remote);
    let (status, mut result): (_, Value) = if let Some(endpoint) = endpoint {
        let base = reqwest::Url::parse(&endpoint)?;
        ensure!(
            base.scheme() == "https"
                || (base.scheme() == "http"
                    && matches!(base.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))),
            "Remote access requires HTTPS or loopback"
        );
        let origin_only = base.path() == "/" && base.query().is_none() && base.fragment().is_none();
        if routed.is_some() {
            ensure!(
                base.username().is_empty() && base.password().is_none() && origin_only,
                "Configure a trusted API origin without credentials or a path"
            );
        }
        ensure!(
            origin_only,
            "Set the remote URL to an origin without a path, query or fragment"
        );
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        let target = base.join(&url)?;
        let mut req = if let Some(data) = body {
            client
                .post(target)
                .header("Idempotency-Key", key)
                .json(&data)
        } else {
            client.get(target)
        };
        if let Some(g) = generation {
            req = req.header("If-Match", g);
        }
        if let Some((_, epoch, digest)) = &routed {
            req = req
                .header("X-ContextPlay-Placement-Epoch", *epoch)
                .header("X-ContextPlay-Placement-SHA256", digest);
        }
        if let Ok(token) = std::env::var("CONTEXTPLAY_TOKEN") {
            req = req.bearer_auth(token);
        }
        let res = req.send().await?;
        if let Some((_, epoch, digest)) = &routed
            && res.status().is_success()
        {
            ensure!(
                res.headers()
                    .get("x-contextplay-placement-epoch")
                    .is_some_and(|v| v == epoch.to_string().as_str())
                    && res
                        .headers()
                        .get("x-contextplay-placement-sha256")
                        .is_some_and(|v| v == digest.as_str()),
                "Cannot confirm route receipt. Check the original request key before retrying"
            );
        }
        let status = res.status();
        (status, response_json(status, &res.bytes().await?)?)
    } else {
        let app: Router = contextplay::router(Service::open(cfg)?);
        let mut req = Request::builder().uri(url);
        if let Some(g) = generation {
            req = req.header("If-Match", g);
        }
        let request = if let Some(data) = body {
            req.method("POST")
                .header("Content-Type", "application/json")
                .header("Idempotency-Key", key)
                .body(Body::from(serde_json::to_vec(&data)?))?
        } else {
            req.body(Body::empty())?
        };
        let res = app.oneshot(request).await?;
        let status = res.status();
        let bytes = to_bytes(res.into_body(), 32 * 1024 * 1024)
            .await
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        (status, response_json(status, &bytes)?)
    };
    if !status.is_success() {
        eprintln!("{result}");
        return Ok(false);
    }
    if let Command::Calls {
        run,
        path,
        visit,
        attempt,
    } = &args.command
    {
        let direct = run.as_deref().is_some_and(addressable);
        let Some(items) = (if direct {
            result.as_array()
        } else {
            result["invocations"].as_array()
        }) else {
            bail!("Missing invocations")
        };
        ensure!(
            direct
                || run
                    .as_ref()
                    .is_none_or(|r| items.iter().any(|v| v["run_id"] == *r)),
            "This run is not among the 50 newest calls. An older run can be read only when its ID has letters, digits and -_:.@"
        );
        result = Value::Array(
            items
                .iter()
                .filter(|v| {
                    run.as_ref().is_none_or(|r| v["run_id"] == *r)
                        && path.as_ref().is_none_or(|p| v["path"] == *p)
                        && visit
                            .is_none_or(|n| v["visit"] == n || n == 1 && v["id"] == "demo-title")
                        && attempt.is_none_or(|n| v["attempt"] == n)
                })
                .cloned()
                .collect(),
        );
    }
    println!("{}", serde_json::to_string_pretty(&result)?);
    if let Command::Platform(action) = &args.command {
        return Ok(action.passed(&result));
    }
    Ok(
        !matches!(args.command, Command::Evaluate { check: true, .. })
            || (result["passed"] == result["cases"] && result["cases"].as_u64().unwrap_or(0) > 0),
    )
}

#[tokio::main]
async fn main() -> ExitCode {
    match run(Args::parse()).await {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(error) => {
            eprintln!(
                "{}",
                json!({"code":"CLI_ERROR","message":error.to_string()})
            );
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::connect_source;

    #[test]
    fn connect_source_is_valid_in_a_page_policy() {
        for (endpoint, source) in [
            (
                "https://issuer.example:8443/token",
                "https://issuer.example:8443",
            ),
            ("https://issuer.example:443/token", "https://issuer.example"),
            ("https://issuer.example/token", "https://issuer.example"),
            ("https://192.0.2.1/token", "https://192.0.2.1"),
            ("http://127.0.0.1:9000/token", "http://127.0.0.1:9000"),
            ("https://[2001:db8::1]:8443/token", "https:"),
            ("https://[2001:db8::1]/token", "https:"),
            ("http://[::1]:9000/token", "http:"),
            ("https://my_issuer.example/token", "https:"),
            ("https://a;b,c.example/token", "https:"),
            ("https://issuer.example./token", "https:"),
        ] {
            let url = reqwest::Url::parse(endpoint).unwrap();
            assert_eq!(connect_source(&url), source, "{endpoint}");
        }
    }
}
