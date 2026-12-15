# ContextPlay planner

`contextplay-plan` is the Rust library for deterministic replay admission and request rendering. The host supplies verified input, binding, and effect-policy facts. The library makes no provider calls.

Add the crate with `cargo add contextplay-plan@0.1.0`. Use `contextplay_plan::decide_json` for the versioned JSON decision envelope and `contextplay_plan::render` to assemble registered requests. The [ContextPlay runtime guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/runtime.md) describes the worker and host responsibilities. See [the service project](https://github.com/contextplay-ai/contextplay) for the CLI and runnable fixtures.

Licensed under Apache-2.0.
