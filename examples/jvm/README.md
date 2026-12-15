# JVM museum observation

These Java 25 lessons use the same synthetic Orbit exhibit as the [museum examples](../README.md). The application opts in with `ObservationRecorder.where` and wraps each graph, agent, tool or model callback it wants to observe. Each model calls a deterministic provider substitute. The example needs a JDK and the local client JAR. It uses no service, credentials or network, and leaves releases untouched.

From the repository root, use the locked Python environment, `gofmt` from Go 1.22 or newer, and JDK 25 or newer to build the JAR. Then select a lesson.

```sh
.venv/bin/python scripts/package-clients.py --output tmp/client-demo
java -cp tmp/client-demo/contextplay-jvm.jar examples/jvm/Museum.java team
```

Replace `team` with `prompt`, `chain` or `tools` to run a smaller path. Omitting the selector runs `team`. Each command prints one JSON object. The `answer` is `Today: Orbit opens at 10:30 in Hall B.` and the `events` array contains the run's observation metadata.

| Lesson | Model callbacks | Catalog reads | Messages staged |
| --- | --- | ---: | ---: |
| `prompt` | `answer` | 0 | 0 |
| `chain` | `research`, `answer` | 0 | 0 |
| `tools` | `answer` | 1 | 0 |
| `team` | `research`, `answer` under separate agents | 1 | 1 |

The provider attempt shares the path and invocation identity of its model callback. In `team`, the researcher reads the catalog and passes the result to the writer. The writer keeps a single preview in memory. Each event contains metadata and is ineligible as replay evidence. See the [JVM client guide](../../sdk/jvm-client/README.md) for limits and explicit export.
