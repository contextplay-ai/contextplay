# JVM museum pull stream

The museum example wraps one synthetic provider stream inside the `answer` model callback. It checks that the same native chunks reach the consumer, including their part indices and tool fragments. Each provider attempt closes once. The example writes the standard metadata snapshot to stdout without contacting a service.

Use Java 25 or newer and run from the repository root.

```sh
build_dir=$(mktemp -d)
javac --release 25 -proc:none -Xlint:all -Werror -d "$build_dir" \
  sdk/jvm-client/src/main/java/ai/contextplay/ObservationRecorder.java \
  examples/jvm/stream/StreamMuseum.java
java -cp "$build_dir" StreamMuseum complete
```

| Mode | Provider evidence |
| --- | --- |
| `complete` | Three sequential chunks with a final marker, followed by EOF |
| `early` | The consumer stops after one chunk |
| `gap` | The source skips a sequence number before EOF |
| `missing` | The source reaches EOF without a final marker |
| `cancel` | The second pull throws a cancellation |
| `failure` | The second pull throws an I/O exception |
| `retry` | The application catches the initial I/O exception and runs a second, complete attempt |

Omit the mode to run `complete`. The model callback handles the expected provider errors, so the model observation completes in every mode. See the [JVM client guide](../../../sdk/jvm-client/README.md#provider-pull-streams) for the scoped API.
