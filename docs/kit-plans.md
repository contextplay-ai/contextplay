# Kit v1 Slides plans

Kit v1 has two preview forms for the built-in `slides/title` binding. Both
replace only the `instruction` slot with an instruction from the host's
approved prompt list. The request supplies the current production revision as
`base` and the current slot digest as `edit.expected_digest`. The optional
comparison runs the original and edited arms. Set `max_calls` to cover
both arms and all allowed attempts. The preview reports the calculated
maximum.

- `scope: prompt` uses inert effects and runs only the isolated title. Provide
  `input.snapshot_id` for a complete saved title invocation against the
  current release, or `input.typed_input_id` for the host-configured title inputs.
- `scope: workflow` starts the complete Slides entry with the configured
  typed inputs. Provide its `input.entry_id` and `input.build_digest`.
  The built-in workflow runs offline with inert effects or approved fixtures.

The inputs discovery response contains the base revision, slot digest and
host input references. Its workflow build digest is null when the configured
worker cannot be measured. Prompt replay remains available in that case.
A workflow plan validates the current worker review when configured. For
unreviewed local workers the digest measures the configured interpreter and
the ContextPlay package tree, excluding bytecode cache directories. Local
unsigned builds trust the host to maintain the interpreter, installed
dependencies, package paths and bytecode caches.

A preview performs no inference and returns `id`, `digest`, `max_calls` and
a UTC `expires_at`. Plans live in the project database outside ordinary
object lists and can be read by the creating principal through submission.
Submit the exact `plan_id` and `digest` pair. The service applies
`platform.plan_ttl_seconds` and `platform.kit_max_plans`, reclaiming expired
entries before admitting new previews. Resolution repeats validation against
the current generation, approved inputs, worker build, policy and call
ceiling. Existing plans must be previewed again after any of those checks
becomes stale.
