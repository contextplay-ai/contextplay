# ContextPlay changelog

## Unreleased

- Clone recursively to include the handbook, examples and benchmark tools. The website and interactive docs share one GitHub Pages deployment.

- The npm package ships compiled JavaScript, declarations and license files. Development sources and tests remain in the repository.
- Slides Studio now wraps the release indicator on small screens when wider system fonts would push it past the viewport.
- ContextPlay and its community repositories use Apache 2.0. The packaged application and SDKs carry license and notice files. See the [repository guide](REPOSITORIES.md) for ownership and update instructions.
- Local SDK experiments now pin the chosen request and input before invoking application callbacks. Retained calls cannot start after an arm closes. An unhandled or suppressed provider failure prevents comparison from continuing. See [experiment isolation](https://github.com/contextplay-ai/contextplay-docs/blob/main/experiment-isolation.md).
- The ordinary Python SDK no longer installs LangGraph. Existing studio checkouts using `uv sync --locked` keep it. Applications that import the built-in worker should install the [worker extra](https://github.com/contextplay-ai/contextplay-docs/blob/main/python-install.md) before upgrading.
- [Optional native packages](https://github.com/contextplay-ai/contextplay-docs/blob/main/native-packages.md) provide a CPython stable ABI wheel and a Node-API module. Each target gets a compatibility catalog with SHA-256 digests.
- The Rust minimum toolchain is declared in the manifests. The planner build identity includes its manifest. Regenerate pending plan previews after updating the worker and refresh operator attestations for the new lockfile. Existing releases stay pinned.
- [Standalone replay](https://github.com/contextplay-ai/contextplay-examples/blob/main/replay.md) supports one registered two-step chain in each example family. The SDK-free files remain runnable directly.
