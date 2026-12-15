//! Local metadata-only authority for model dispatch reservations.
#![forbid(unsafe_code)]

#[path = "dispatch/ledger.rs"]
mod ledger;
#[path = "dispatch/postgres.rs"]
mod postgres;
#[path = "dispatch/protocol.rs"]
mod protocol;
#[path = "dispatch/quota_pin.rs"]
mod quota_pin;
#[path = "dispatch/recovery.rs"]
mod recovery;
#[path = "dispatch/witness.rs"]
mod witness;

use clap::Parser;
use protocol::{Code, MAX_DOCUMENT, Policy, Request, Response};
use serde_json::json;
use std::{
    io::{self, Read, Write},
    path::PathBuf,
    process::ExitCode,
};

#[derive(Parser)]
struct Args {
    #[arg(long)]
    config: PathBuf,
    /// Optional host pin over the exact policy file, verified before resolving storage.
    #[arg(long)]
    expected_config_sha256: Option<String>,
    /// Verify an independently pinned inventory with dispatch stopped. Does not issue permits.
    #[arg(long, requires = "expected_config_sha256")]
    verify_recovery: bool,
}

fn execute(args: Args) -> Response {
    if args.verify_recovery {
        return recovery::verify(
            &args.config,
            args.expected_config_sha256
                .as_deref()
                .ok_or(Code::InvalidConfig)?,
        );
    }
    let mut bytes = Vec::new();
    io::stdin()
        .take(MAX_DOCUMENT + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| Code::InvalidRequest)?;
    if bytes.len() as u64 > MAX_DOCUMENT {
        return Err(Code::InvalidRequest);
    }
    let request = serde_json::from_slice::<Request>(&bytes).map_err(|_| Code::InvalidRequest)?;
    request.validate()?;
    let (policy, storage) = Policy::load(&args.config, args.expected_config_sha256.as_deref())?;
    match storage {
        protocol::Storage::Sqlite(files) => ledger::apply(&policy, &files, request),
        protocol::Storage::Postgres(pg) => postgres::apply(&policy, &pg, request),
    }
}

fn main() -> ExitCode {
    // Never print parser diagnostics containing untrusted input.
    let result = Args::try_parse()
        .map_err(|_| Code::InvalidRequest)
        .and_then(execute);
    let (body, success) = match result {
        Ok(body) => (body, true),
        Err(code) => (json!({"ok": false, "code": code.as_str()}), false),
    };
    if writeln!(io::stdout().lock(), "{body}").is_ok() && success {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}
