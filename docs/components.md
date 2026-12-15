# Review a shared prompt change

Two workflows can use the same style rule under different local names. Use a stable project ID to find the consumers, then review a separate draft for each workflow you intend to change. Each workflow keeps its own release and approved revision. The workbench, CLI and HTTP API use the same saved versions.

## Edit in the workbench

1. Open **Versions** and find **Shared components**. With an unmapped workflow, choose **Import example**. Inspect the offline headline manifest and choose **Register workflow**. This creates a separate workflow. Nothing is registered just by opening the dialog. Return to **Versions**. Register a second copy to see two consumers of the same style.
2. To work on a separate branch, choose **Create branch** and use **Switch** on its row. Return to **Versions** and confirm the branch name and generation. Opening a version directly gives you a detached view. A detached view or an unsaved Playground edit allows inspection only.
3. Choose **Inspect** beside `headline-style`. The editor loads the current fragment and shows the selected version's revision. **Visible registrations** shows the original workflow pins, affected calls, included fragments and downstream agents that your permissions allow you to see.
4. Change **Component text** to “One idea per line.” For a structured fragment edit the JSON and retain the include structure. Choose **Preview changes**. Review the effective fields, complete JSON diff and proposed source. **Edit again** returns to the text. Any further save requires another preview.
5. Choose **Save revision**. Playground opens the changed context field on the new branch version. Run the prompt or workflow to inspect the result. The example has one synthetic call in either scope. Other workflows and active releases keep their own pins.

If a teammate advances the branch after preview, close the stale review, refresh Versions and inspect again. A manual override can block editing that field. Check the version basis and use an unshadowed parent if necessary. Do not publish a new revision without the normal evaluation and review process.



## Register a consumer

Use a disposable project with the [local CLI prerequisites](platform-cli.md) and jq. Save this as `style.yaml`. The synthetic writer returns the style instruction so you can see exactly which revision ran.

```yaml
id: style-demo
format: 1
output_agent: writer
entry_schema:
  type: object
  properties: {topic: {type: string}}
  required: [topic]
models: {classic: {provider: offline, name: "synthetic:1"}}
fragments:
  voice: Write a short title.
  wrapper: {$include: voice}
# This workflow calls the reusable headline-style component "voice".
component_ids: {voice: headline-style}
agents:
  - id: writer
    calls:
      - id: title
        context:
          system_prompt: {$include: wrapper}
          user_prompt: "{{ entry.topic }}"
          model: {id: classic}
        offline_output: "{{ context.system_prompt }}"
```

```sh
contextplay platform import style.yaml > registered.json
base=$(jq -er .default_version registered.json)
contextplay platform branch style-demo copyedit "$base"
contextplay platform component-impact headline-style
```

Look for `writer/title` and `system_prompt` under `bindings`. The reference is indirect through `wrapper`. Impact reports visible registrations, including the original revision even after a branch changes. It omits prompt values. The same ID may identify different pinned revisions. See [lock format and limits](component-locks.md) and [team permissions](team-components.md).

## Inspect the branch and preview a replacement

```sh
contextplay platform show style-demo branches copyedit > head.json
head_id=$(jq -er .version head.json)
generation=$(jq -er .generation head.json)
contextplay platform show style-demo component-states "$head_id" > state.json
revision=$(jq -er '.components["headline-style"].revision' state.json)
printf '%s\n' 'Keep one idea per line.' > replacement.yaml
contextplay platform component-revision style-demo headline-style replacement.yaml \
  --branch copyedit --generation "$generation" --revision "$revision" > review.json
jq '{changes, bindings, revision, preview_digest}' review.json
```

Check the before and after values at `/writer/title/system_prompt`. Preview leaves the branch head unchanged. Protect these files as payloads. After reviewing the edit, save it with the same inputs and a fresh request key.

```sh
contextplay platform component-revision style-demo headline-style replacement.yaml \
  --branch copyedit --generation "$generation" --revision "$revision" \
  --apply "$(jq -er .preview_digest review.json)" > saved.json
contextplay platform show style-demo component-states "$(jq -er .version.id saved.json)"
```

The new head is generation 2. Run and evaluate that exact version before [governed review](governance.md). Repeat for any other intended consumers. No edit here changes main, a release pointer or an unrelated workflow. There is no project-wide mutable component head or automatic rollout.

## Resolve conflicts

* For a stale generation, revision or preview digest, inspect the current head and preview again. Reuse an idempotency key only for a retry of the identical request.
* Explicit edits in a touched dimension block replacement, even if equal to the original value. Check `overrides`. A manual child without component provenance falls back to the registration basis. Start from an unshadowed version and reapply unrelated edits. A previously saved component head can be revised again.
* To change the include graph or add mappings to an immutable registration, register a new workflow ID. Use an operator catalog entry for governed releases. Unmapped workflows retain their original lock format. Refresh existing plans when upgrading because planner source bytes participate in their identity.
* Split large edits. Preview rejects a detailed diff over 16,384 changes or 1 MiB of JSON Pointer text. Ordinary run and version comparisons can represent a large change by replacing the root at the empty pointer.

Run `node tests/components.mjs` after building. The suite creates a disposable registry, checks two consumers and a legacy workflow, races two saves, reverts an edit, and executes both scopes.
