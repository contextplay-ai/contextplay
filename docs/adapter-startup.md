# Python adapter startup checks

Applications can use the opt-in `contextplay.integrations.startup` gate before constructing a provider client or running an experiment. Keep the descriptor and probe functions with the trusted application build. Do not derive expected versions from installed package metadata, invocation input or a remote manifest.

Provide an exact distribution version such as `1.2.3` and an explicit tuple of Python major and minor versions such as `("3.13", "3.14")`. The descriptor names the adapter, package, provider and call type. It declares the installed hooks in protocol order, whether the hook can mutate context, the recursion guard (`contextvar` or `explicit`), stream mode (`none`, `pull` or `push`), retry owner (`none`, `adapter`, `provider` or `framework`) and the renderer revision when available.

`probe(descriptor, checks)` checks compatibility before invoking the application-supplied synchronous probes. Use read-only structural checks for the declared provider and call type. Inspect the installed hook or runner interfaces and check any required local registrations. Never dispatch inference while probing. A check must return literal `True` to enable its capability. An absent, failed or raising check disables that capability. A missing distribution, version mismatch, malformed descriptor or unsupported Python version blocks the entire descriptor.

| Capability | Evidence the application should check |
| --- | --- |
| `observe` | A scoped observer and a provider request hook. The startup report lists omitted hooks so callers can see the limits of observation. |
| `call_replay` | A provider request hook and a way to reconstruct and patch the complete ordered request with verified inputs. |
| `rebuild` | A versioned renderer, a complete input read set and a source map. |
| `node` | Registered callable, state codec, application build, isolated dependencies and effect policy. |
| `branch` | Forkable pre-step state, dependency lineage, joins and a bounded native runner. |
| `workflow` | Registered root, input schema, isolated run and binding replacement mechanism. |
| `promotion` | Stable logical binding and a resolver installed in the deployed application. |

Call `report.require("call_replay")` before isolated replay and `report.require("workflow")` before full execution. Unknown or disabled capabilities raise `UnsupportedCapability` with stable reason codes. `report.as_dict()` publishes the exact checked runtime, installed version when available, omitted hook names and individual decisions. It does not include probe exception text.

A startup pass establishes the local boundary tested by the application. Certification additionally requires the capability-specific behavior tests in [handoff section 19](sources.md), including negative cases. Capture metadata can still be partial at runtime. Reject incomplete execution evidence and enforce normal source, state, scope and effect checks at dispatch.
