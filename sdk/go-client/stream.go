package contextplay

import (
	"context"
	"io"
)

const maxObservationStreamChunks = 1_000_000_000

// StreamChunkMetadata contains the provider adapter's metadata for one chunk.
// Sequence starts at one and increases by one. Final explicitly marks the last
// chunk. The observer does not query or inspect the native chunk.
type StreamChunkMetadata struct {
	Sequence uint64
	Final    bool
}

// ProviderStream adapts one native pull stream. Pull returns io.EOF on normal
// exhaustion. Close, when supplied, releases the stream and runs after the
// final pull or early exit. Open may return a Close function alongside an error
// if a partially opened stream needs cleanup.
type ProviderStream[T any] struct {
	Pull  func(context.Context) (T, StreamChunkMetadata, error)
	Close func() error
}

type observationStream struct {
	status  string
	summary observationStreamSummary
}

type observationStreamSummary struct {
	Chunks     uint32 `json:"chunks"`
	SequenceOK bool   `json:"sequence_ok"`
	FinalSeen  bool   `json:"final_seen"`
	Exhausted  bool   `json:"exhausted"`
}

func (summary *observationStreamSummary) chunk(metadata StreamChunkMetadata) {
	if summary.Chunks == maxObservationStreamChunks {
		summary.SequenceOK = false
	} else {
		summary.Chunks++
	}
	if metadata.Sequence != uint64(summary.Chunks) || summary.FinalSeen {
		summary.SequenceOK = false
	}
	summary.FinalSeen = summary.FinalSeen || metadata.Final
}

// ObserveProviderStream opens one provider attempt and delivers each native
// chunk to consume. Returning false stops promptly without another pull.
// An explicit io.EOF from Pull is required to observe exhaustion. The
// application owns retries and can use this function without an observation run.
// ObserveProviderStream checks the context before opening and before each
// pull. The open and pull callbacks should honor cancellation while running.
//
// A supplied Close runs once. An open, pull or consumer error or panic takes
// precedence over a cleanup failure. In the absence of an earlier failure, a
// cancellation observed before cleanup takes precedence over a cleanup
// failure. An otherwise unaccompanied cleanup error or panic is propagated.
func ObserveProviderStream[T any](
	ctx context.Context,
	open func(context.Context) (ProviderStream[T], error),
	consume func(T) (bool, error),
) error {
	capture := observationStream{
		status:  "error",
		summary: observationStreamSummary{SequenceOK: true},
	}
	_, err := observeProvider(ctx, &capture, func(ctx context.Context) (result struct{}, err error) {
		var stream ProviderStream[T]
		finished := false
		defer func() {
			// Preserve cancellation observed before cleanup and any original
			// application error, including a wrapped cancellation.
			if finished && err == nil {
				err = ctx.Err()
			}
			cancelled := finished && err != nil && observationCancelled(ctx, err)
			closeErr, closePanic, closeReturned := closeProviderStream(stream.Close)
			if !finished {
				return // The original panic is still unwinding.
			}
			if err == nil {
				if !closeReturned {
					panic(closePanic)
				}
				err = closeErr
				if err == nil {
					err = ctx.Err()
				}
				// Close can cancel its own context while returning a separate error.
				cancelled = err != nil && observationCancelled(context.Background(), err)
			}
			switch {
			case cancelled:
				capture.status = "cancelled"
			case err != nil:
				capture.status = "error"
			case capture.summary.Exhausted && capture.summary.SequenceOK && capture.summary.FinalSeen:
				capture.status = "complete"
			default:
				capture.status = "incomplete"
			}
		}()

		err = ctx.Err()
		if err == nil {
			stream, err = open(ctx)
		}
		if err == nil {
			err = consumeProviderStream(ctx, stream.Pull, consume, &capture.summary)
		}
		finished = true
		return result, err
	})
	return err
}

func consumeProviderStream[T any](
	ctx context.Context,
	pull func(context.Context) (T, StreamChunkMetadata, error),
	consume func(T) (bool, error),
	summary *observationStreamSummary,
) error {
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		chunk, metadata, err := pull(ctx)
		switch err {
		case io.EOF:
			summary.Exhausted = true
			return nil
		case nil:
		default:
			return err
		}
		summary.chunk(metadata)
		keepGoing, err := consume(chunk)
		if err != nil || !keepGoing {
			return err
		}
	}
}

func closeProviderStream(close func() error) (err error, panicValue any, returned bool) {
	if close == nil {
		return nil, nil, true
	}
	defer func() { panicValue = recover() }()
	return close(), nil, true
}
