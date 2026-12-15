# Go provider pull stream

This offline example passes synthetic native chunk pointers through a single
model callback. It checks chunk identity, pull counts, close counts, and
returned error identity before writing the standard observation snapshot.
The fixture includes text, tool fragments, and a part index.

From the Go client module directory, run one of these modes.

```sh
cd sdk/go-client
go run ../../examples/go/stream/main.go complete
go run ../../examples/go/stream/main.go early
go run ../../examples/go/stream/main.go gap
go run ../../examples/go/stream/main.go missing
go run ../../examples/go/stream/main.go cancel
go run ../../examples/go/stream/main.go failure
go run ../../examples/go/stream/main.go retry
```

| Mode | Provider events | Stream outcome |
| --- | --- | --- |
| `complete` (default) | `complete` | Three contiguous chunks, final marker, then EOF |
| `early` | `incomplete` | Consumer stops after one chunk |
| `gap` | `incomplete` | Sequences 1, 3, and 4, then EOF |
| `missing` | `incomplete` | Three chunks and EOF with no final marker |
| `cancel` | `cancelled` | Cancellation after one delivered chunk |
| `failure` | `error` | Provider failure after one delivered chunk |
| `retry` | `error`, then `complete` | Application starts a second attempt after the first fails |

Every mode also emits the successful `answer` model event for run
`stream-demo`. The application handles the transport outcomes inside the
model callback. Standard output contains only the snapshot JSON.
