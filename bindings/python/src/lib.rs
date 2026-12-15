#![forbid(unsafe_code)]
//! Optional CPython ABI adapter for the bounded pure Rust decision boundary.

use contextplay_plan::{MAX_DOCUMENT_BYTES, decide_json, render::render_json};
use pyo3::{exceptions::PyRuntimeError, prelude::*, types::PyBytes};

#[pyfunction]
fn decide<'py>(py: Python<'py>, document: &Bound<'py, PyBytes>) -> PyResult<Bound<'py, PyBytes>> {
    dispatch(py, document, false)
}

/// Compile resolved context without invoking a provider or a workflow.
#[pyfunction]
fn render<'py>(py: Python<'py>, document: &Bound<'py, PyBytes>) -> PyResult<Bound<'py, PyBytes>> {
    dispatch(py, document, true)
}

fn dispatch<'py>(
    py: Python<'py>,
    document: &Bound<'py, PyBytes>,
    rendering: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let bytes = document.as_bytes();
    let input = if bytes.len() as u64 <= MAX_DOCUMENT_BYTES {
        bytes.to_vec()
    } else {
        Vec::new()
    };
    let operation = if rendering { render_json } else { decide_json };
    let output = py
        .detach(move || operation(&input))
        .map_err(|_| PyRuntimeError::new_err("Unable to serialize the planner decision"))?;
    PyBytes::new_with(py, output.len(), |bytes| {
        bytes.copy_from_slice(&output);
        Ok(())
    })
}

#[pymodule]
fn contextplay_plan_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(decide, module)?)?;
    module.add_function(wrap_pyfunction!(render, module)?)?;
    Ok(())
}
