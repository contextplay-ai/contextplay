# ContextPlay for Node.js

Test an edit to a model call with an approved input, then try the same edit through your workflow. ContextPlay records both traces so you can see which calls ran and which inputs changed.

## Install

Use Node.js 20 or later. The package includes ES modules and TypeScript declarations.

```sh
npm install @contextplay/sdk@0.1.0
```

TypeScript projects also need the Node.js declarations for their runtime. For Node.js 24, run `npm install --save-dev typescript @types/node@24` and use `NodeNext` module resolution.

## Compare two scopes

Save this as `experiment.mjs` and run `node experiment.mjs`. This example uses two plain functions and a deterministic model. It runs offline without a server or API key.

```js
import { Experiment } from "@contextplay/sdk";

const release = { extract: { prefix: "" }, writer: { prefix: "Open at " } };
const experiment = new Experiment(
  release,
  (step, recipe, input) => ({ prefix: recipe.prefix, input }),
  (step, request) => request.prefix + request.input,
  (entry, invoke) => invoke("writer", invoke("extract", entry)),
);

const edit = { step: "writer", field: "prefix", value: "Close at " };
const single = experiment.run("prompt", edit, {
  snapshot: { step: "writer", inputs: "06:40" },
  compare: true,
});
const full = experiment.run("workflow", edit, { entry: "06:40" });

console.log(single.baseline.result, "→", single.candidate.result);
console.log(single.candidate.calls.map(call => call.step));
console.log(full.candidate.calls.map(call => call.step));
```

The edit changes “Open at 06:40” to “Close at 06:40”. The first trace contains only `writer`. The second contains `extract` and `writer`. Both use the same release. Keep application side effects staged while comparing candidates.

## Install from source

If the registry does not list this scoped version, build the same package from a reviewed ContextPlay checkout. Run these commands at the repository root.

```sh
npm ci --prefix sdk/typescript --ignore-scripts
npm run build --prefix sdk/typescript
npm pack ./sdk/typescript --ignore-scripts
```

In your app, run `npm install /path/to/contextplay-sdk-0.1.0.tgz`. Keep the import as `@contextplay/sdk`.

## Next steps

- Read the [SDK guide](https://contextplay-ai.github.io/contextplay/docs/handbook/platform-sdk.html) for signed releases and observation.
- Try [streaming examples](https://github.com/contextplay-ai/contextplay-examples/tree/main/streaming) for callback-based providers.
- The optional planner, renderer and sidecar transports require the corresponding [host components](https://contextplay-ai.github.io/contextplay/docs/handbook/native-packages.html).

[Source and issues](https://github.com/contextplay-ai/contextplay) · Apache 2.0
