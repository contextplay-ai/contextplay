#![deny(unsafe_code)]
// The Node-API derive macro supplies the generated unsafe ABI glue.
//! Optional Node-API adapter for the bounded pure Rust decision boundary.

use contextplay_plan::{decide_json, render::render_json};
use napi::{Error, Result, bindgen_prelude::Buffer};
use napi_derive::napi;

/// Return owned UTF-8 JSON bytes for one decision document.
#[napi]
pub fn decide(document: Buffer) -> Result<Buffer> {
    decide_json(document.as_ref())
        .map(Into::into)
        .map_err(|_| Error::from_reason("Unable to serialize the planner decision"))
}

/// Compile resolved context without invoking a provider or a workflow.
#[napi]
pub fn render(document: Buffer) -> Result<Buffer> {
    render_json(document.as_ref())
        .map(Into::into)
        .map_err(|_| Error::from_reason("Unable to serialize the rendered request"))
}
