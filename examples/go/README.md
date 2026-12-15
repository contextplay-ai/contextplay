# Observe museum workflows with Go

Run one of four lessons to see how ContextPlay records terminal metadata from
ordinary Go callbacks. All model attempts are deterministic fixture functions.
The catalog and the staged message live in memory. The example uses Go 1.22 or
later and runs offline without credentials.

From the repository root, choose a lesson.

```sh
(cd sdk/go-client && GOPROXY=off GOWORK=off go run ../../examples/go/main.go prompt)
(cd sdk/go-client && GOPROXY=off GOWORK=off go run ../../examples/go/main.go chain)
(cd sdk/go-client && GOPROXY=off GOWORK=off go run ../../examples/go/main.go tools)
(cd sdk/go-client && GOPROXY=off GOWORK=off go run ../../examples/go/main.go team)
```

Omit the lesson name to run `team`. Each command writes a single JSON object
with `lesson`, `answer`, `catalog_reads`, `messages_staged`, and `events`.
The answer is **Today: Orbit opens at 10:30 in Hall B.**

| Lesson | Application callbacks | Catalog reads | Messages staged |
| --- | --- | ---: | ---: |
| `prompt` | Answer from a supplied fact | 0 | 0 |
| `chain` | Research from a supplied fact, then answer | 0 | 0 |
| `tools` | Read the catalog, then answer | 1 | 0 |
| `team` | A researcher reads the catalog and researches. A guide answers and stages one message for preview. | 1 | 1 |

In `team`, look for model paths `["researcher","research"]` and
`["guide","answer"]`. Each model hook has a matching synthetic provider
attempt with the same invocation ID and parent ID. The attempt has boundary
`client_request` and number `1`. The application's answer and message content
stay out of the event metadata.

This example takes a local snapshot for inspection. Messages staged during the
team lesson are previews only. The program submits no HTTP requests and
exercises no replay or release operations. For the reusable recorder API, see
the [Go SDK guide](../../sdk/go-client/README.md#capture-metadata-from-application-callbacks).
