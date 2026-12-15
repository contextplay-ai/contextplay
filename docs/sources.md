# Design provenance

ContextPlay uses revision 1.0 of the engineering handoff, chapters 03–48. The [platform design](platform-architecture.md), [acceptance review](acceptance-review.md) and [public contracts](kit-public.md) describe the implementation. The slide example predates the general workbench and remains a regression case.

## What the experiments must prove

Edit the second call once. Try either scope first, starting without a trace, then repeat with approved saved inputs. The prompt run invokes only the selected provider. The workflow starts at the beginning, carries the same edit to the selected binding and reports any skipped target. Comparison is optional. Experiments must preserve the active release and stage effects. See [local checks](verification.md) for the tested boundaries.

## Source inventory

Original design materials stay outside the public source tree. Maintainers with the original files can compare these SHA-256 values and run `scripts/verify.sh --handoff` for the additional appendix tests. The ordinary checks use the versioned schemas and synthetic fixtures in [contracts](../contracts/).

| Material | SHA-256 |
| --- | --- |
| Engineering handoff | `537f8f2304b1f9583a6b77757b1c242fa1bb420f57c67e4f2cabe9dae6dfc292` |
| Architecture PDF | `af1d229c689fefd41d9a94df2367361468dbafcf42304479a6bd8ef0e1037993` |
| Engineering kit | `5a0a2a9ca5748ea995285972fed761b2ec791b9b04726b286ea8d152d5ffbe54` |
| Earlier slide proposal | `929290fd5debfc9d19b5fea46039fa2212804b90353d00910013a9cac00377a3` |
| Earlier slide companion | `6aa021854894e2a282243e78c2617802b8cc4c11b574ab61c912b13cd070df33` |
