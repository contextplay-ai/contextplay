# Service objectives in Operations

Enable `objectives.enabled` in the team configuration, connect with an operator credential, and open **Operations**. **Refresh metrics** reloads the tenant's operational aggregates under the existing connection.

- Registry and preview show eligible requests, success, latency summaries and the two registry error-budget burn windows. A threshold warning distinguishes elevated burn from sparse or incomplete observations.
- Capture intake shows observed server request timings and accepted record counts. Local exporter drops and unconfirmed records appear separately from intake success.
- Interactive queue shows the first-claim p95 and its configured target. When jobs still await a claim, the displayed percentile is a lower bound. Rolling quota waits are shown separately.
- Release propagation shows acknowledgements from eligible healthy processes grouped by region and release generation. Pending, late and unconfirmed counts remain separate. A capacity warning appears when signals were refused, including when there are no updates to show.

The objectives panel displays no raw prompts, responses, job or workflow IDs, process IDs, or release references. Partial and unavailable reports are labeled. When optional objectives are unavailable, the existing operational counters remain visible. The [collector](collector.md) has separate controls. With intake enabled, Collector capacity shows shared batch, event, byte and encrypted storage usage even when objectives are off. Missing storage measurements are labeled unavailable.

Run `CONTEXTPLAY_TEAM_BROWSER=1 node tests/team.mjs` after building ContextPlay. The Chromium test uses a disposable team server for actual job and objective reads and injects aggregate responses to check warnings, empty states, omitted identifiers and overflow at 320, 768 and 1440 pixels.
