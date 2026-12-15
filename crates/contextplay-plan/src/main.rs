#![forbid(unsafe_code)]
//! Process-isolated JSON entry point for cross-runtime conformance tests.

use contextplay_plan::{MAX_DOCUMENT_BYTES, decide_json, render::render_json};
use std::io::{self, Read, Write};

fn main() -> Result<(), io::Error> {
    let mut args = std::env::args_os().skip(1);
    let operation = match args.next() {
        None => decide_json,
        Some(flag) if flag == "--render" && args.next().is_none() => render_json,
        _ => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected [--render]",
            ));
        }
    };
    let mut bytes = Vec::new();
    io::stdin()
        .lock()
        .take(MAX_DOCUMENT_BYTES + 1)
        .read_to_end(&mut bytes)?;
    let mut output = io::stdout().lock();
    output.write_all(&operation(&bytes)?)?;
    writeln!(output)
}
