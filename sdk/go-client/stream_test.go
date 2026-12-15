package contextplay

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"sync"
	"testing"
)

func TestProviderStreamTermination(t *testing.T) {
	providerError := errors.New("private provider error")
	consumerError := errors.New("private consumer error")
	closeError := errors.New("private close error")
	cancelError := fmt.Errorf("private provider cancellation: %w", context.Canceled)
	final := StreamChunkMetadata{Sequence: 1, Final: true}
	next := StreamChunkMetadata{Sequence: 2}
	tests := []struct {
		name                   string
		metadata               []StreamChunkMetadata
		stop, cancel           bool
		cancelOnClose          bool
		open, pull, use, close error
		wantErr                error
		status                 string
		summary                observationStreamSummary
		pulls                  int
	}{
		{name: "complete", metadata: []StreamChunkMetadata{{Sequence: 1}, {Sequence: 2, Final: true}},
			status: "complete", summary: observationStreamSummary{2, true, true, true}, pulls: 3},
		{name: "early after final", metadata: []StreamChunkMetadata{final}, stop: true,
			status: "incomplete", summary: observationStreamSummary{1, true, true, false}, pulls: 1},
		{name: "late chunk", metadata: []StreamChunkMetadata{final, next},
			status: "incomplete", summary: observationStreamSummary{2, false, true, true}, pulls: 3},
		{name: "gap", metadata: []StreamChunkMetadata{{Sequence: 1}, {Sequence: 3, Final: true}},
			status: "incomplete", summary: observationStreamSummary{2, false, true, true}, pulls: 3},
		{name: "duplicate", metadata: []StreamChunkMetadata{{Sequence: 1}, final},
			status: "incomplete", summary: observationStreamSummary{2, false, true, true}, pulls: 3},
		{name: "missing final", metadata: []StreamChunkMetadata{{Sequence: 1}},
			status: "incomplete", summary: observationStreamSummary{1, true, false, true}, pulls: 2},
		{name: "empty EOF", status: "incomplete", summary: observationStreamSummary{0, true, false, true}, pulls: 1},
		{name: "pull failure beats close", metadata: []StreamChunkMetadata{final}, pull: providerError,
			close: closeError, wantErr: providerError, status: "error",
			summary: observationStreamSummary{1, true, true, false}, pulls: 2},
		{name: "pull failure beats close cancellation", pull: providerError, cancelOnClose: true,
			wantErr: providerError, status: "error", summary: observationStreamSummary{0, true, false, false}, pulls: 1},
		{name: "standalone close failure", metadata: []StreamChunkMetadata{final}, close: closeError,
			wantErr: closeError, status: "error", summary: observationStreamSummary{1, true, true, true}, pulls: 2},
		{name: "close failure with close cancellation", close: closeError, cancelOnClose: true,
			wantErr: closeError, status: "error", summary: observationStreamSummary{0, true, false, true}, pulls: 1},
		{name: "cancellation during successful close", cancelOnClose: true,
			wantErr: context.Canceled, status: "cancelled", summary: observationStreamSummary{0, true, false, true}, pulls: 1},
		{name: "open failure", open: providerError, close: closeError, wantErr: providerError,
			status: "error", summary: observationStreamSummary{0, true, false, false}},
		{name: "consumer failure", metadata: []StreamChunkMetadata{final}, use: consumerError,
			wantErr: consumerError, status: "error", summary: observationStreamSummary{1, true, true, false}, pulls: 1},
		{name: "consumer EOF is an error", metadata: []StreamChunkMetadata{final}, use: io.EOF,
			wantErr: io.EOF, status: "error", summary: observationStreamSummary{1, true, true, false}, pulls: 1},
		{name: "cancel before next pull", metadata: []StreamChunkMetadata{final}, cancel: true, close: closeError,
			wantErr: context.Canceled, status: "cancelled", summary: observationStreamSummary{1, true, true, false}, pulls: 1},
		{name: "wrapped cancellation", pull: cancelError, close: closeError,
			wantErr: cancelError, status: "cancelled", summary: observationStreamSummary{0, true, false, false}, pulls: 1},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			run := observationTestRun(t, "stream", ObservationLimits{})
			chunks := []*string{ptrStreamTest("private native chunk one"), ptrStreamTest("private native chunk two")}
			pulls, delivered, closes := 0, 0, 0
			_, modelErr := Observe(run.Context(context.Background()), ObservationModel, "answer",
				func(ctx context.Context) (struct{}, error) {
					ctx, cancel := context.WithCancel(ctx)
					defer cancel()
					err := ObserveProviderStream(ctx, func(ctx context.Context) (ProviderStream[*string], error) {
						return ProviderStream[*string]{
							Pull: func(current context.Context) (*string, StreamChunkMetadata, error) {
								if current != ctx {
									t.Error("pull did not receive the open context")
								}
								index := pulls
								pulls++
								if index < len(test.metadata) {
									return chunks[index], test.metadata[index], nil
								}
								if test.pull != nil {
									return nil, StreamChunkMetadata{}, test.pull
								}
								return nil, StreamChunkMetadata{}, io.EOF
							},
							Close: func() error {
								closes++
								if body, _ := run.Snapshot(); body != nil {
									t.Error("terminal event recorded before close returned")
								}
								if test.cancelOnClose {
									cancel()
								}
								return test.close
							},
						}, test.open
					}, func(chunk *string) (bool, error) {
						if chunk != chunks[delivered] {
							t.Error("native chunk changed")
						}
						delivered++
						if test.cancel {
							cancel()
						}
						return !test.stop, test.use
					})
					if err != test.wantErr {
						t.Errorf("return error = %v, want %v", err, test.wantErr)
					}
					return struct{}{}, nil
				})
			if modelErr != nil || closes != 1 || pulls != test.pulls || delivered != int(test.summary.Chunks) {
				t.Fatalf("model error or wrong counts: closes=%d pulls=%d delivered=%d", closes, pulls, delivered)
			}
			body, loss := run.Snapshot()
			if loss != (ObservationLoss{}) || bytes.Contains(body, []byte("private")) {
				t.Fatalf("lost events or leaked content: %+v", loss)
			}
			events := observationTestEvents(t, body)
			if len(events) != 2 || events[0].Status != test.status || events[0].Kind != "provider" ||
				events[0].Stream == nil || *events[0].Stream != test.summary || events[1].Stream != nil {
				t.Fatalf("unexpected stream observation: %s", body)
			}
		})
	}
}

func ptrStreamTest(value string) *string { return &value }

func TestProviderStreamPanicAndMissingScope(t *testing.T) {
	primary := &struct{ text string }{"private producer panic"}
	cleanup := &struct{ text string }{"private cleanup panic"}
	soft := errors.New("private producer error")
	for _, test := range []struct {
		name string
		pull func(context.Context) (int, StreamChunkMetadata, error)
		want any
	}{
		{"primary panic", func(context.Context) (int, StreamChunkMetadata, error) { panic(primary) }, primary},
		{"close panic", func(context.Context) (int, StreamChunkMetadata, error) { return 0, StreamChunkMetadata{}, io.EOF }, cleanup},
		{"primary error", func(context.Context) (int, StreamChunkMetadata, error) { return 0, StreamChunkMetadata{}, soft }, nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			closes := 0
			defer func() {
				if got := recover(); got != test.want || closes != 1 {
					t.Errorf("panic identity or close count changed")
				}
			}()
			err := ObserveProviderStream(context.Background(), func(context.Context) (ProviderStream[int], error) {
				return ProviderStream[int]{Pull: test.pull, Close: func() error {
					closes++
					panic(cleanup)
				}}, nil
			}, func(int) (bool, error) { return true, nil })
			if err != soft {
				t.Error("primary error changed")
			}
		})
	}
}

func TestProviderStreamConcurrentAttemptsAndCaptureLoss(t *testing.T) {
	run := observationTestRun(t, "stream", ObservationLimits{})
	ctx := run.Context(context.Background())
	entered, release := make(chan struct{}), make(chan struct{})
	_, _ = Observe(ctx, ObservationAgent, "writer", func(ctx context.Context) (int, error) {
		return Observe(ctx, ObservationModel, "answer", func(ctx context.Context) (int, error) {
			var worker sync.WaitGroup
			worker.Add(1)
			go func() {
				defer worker.Done()
				err := ObserveProviderStream(ctx, func(context.Context) (ProviderStream[int], error) {
					close(entered)
					<-release
					return ProviderStream[int]{Pull: func(context.Context) (int, StreamChunkMetadata, error) {
						return 0, StreamChunkMetadata{}, io.EOF
					}}, nil
				}, func(int) (bool, error) { return true, nil })
				if err != nil {
					t.Error(err)
				}
			}()
			<-entered
			value, err := ObserveProvider(ctx, func(context.Context) (int, error) { return 42, nil })
			close(release)
			worker.Wait()
			return value, err
		})
	})
	body, loss := run.Snapshot()
	events := observationTestEvents(t, body)
	if loss != (ObservationLoss{}) || len(events) != 4 {
		t.Fatalf("unexpected events or losses: %s %+v", body, loss)
	}
	unary, stream, model, agent := events[0], events[1], events[2], events[3]
	if unary.Attempt != 2 || stream.Attempt != 1 || unary.Stream != nil || stream.Stream == nil ||
		stream.InvocationID != model.InvocationID || stream.ParentID != agent.InvocationID ||
		len(stream.Path) != 2 || stream.Path[0] != "writer" || stream.Path[1] != "answer" {
		t.Fatalf("unexpected attempt identity: %s", body)
	}

	small := observationTestRun(t, "small", ObservationLimits{MaxEvents: 1})
	_, _ = Observe(small.Context(context.Background()), ObservationModel, "answer", func(ctx context.Context) (int, error) {
		_, _ = ObserveProvider(ctx, func(context.Context) (int, error) { return 42, nil })
		var delivered, closes int
		err := ObserveProviderStream(ctx, func(context.Context) (ProviderStream[int], error) {
			return ProviderStream[int]{
				Pull: func(context.Context) (int, StreamChunkMetadata, error) {
					return 43, StreamChunkMetadata{Sequence: 1}, nil
				},
				Close: func() error { closes++; return nil },
			}, nil
		}, func(value int) (bool, error) { delivered = value; return false, nil })
		if err != nil || delivered != 43 || closes != 1 {
			t.Error("capture loss changed stream execution")
		}
		return 0, nil
	})
	_, loss = small.Snapshot()
	if loss.EventLimit != 2 {
		t.Fatalf("loss = %+v", loss)
	}
}

func TestProviderStreamChunkCountSaturates(t *testing.T) {
	summary := observationStreamSummary{Chunks: maxObservationStreamChunks - 1, SequenceOK: true}
	summary.chunk(StreamChunkMetadata{Sequence: maxObservationStreamChunks})
	if !summary.SequenceOK || summary.Chunks != maxObservationStreamChunks {
		t.Fatalf("maximum valid count changed: %+v", summary)
	}
	summary.chunk(StreamChunkMetadata{Sequence: maxObservationStreamChunks + 1, Final: true})
	if summary.SequenceOK || !summary.FinalSeen || summary.Chunks != maxObservationStreamChunks {
		t.Fatalf("count did not saturate or last marker lost: %+v", summary)
	}
}

func TestProviderStreamCancelledBeforeOpenAndDuringPull(t *testing.T) {
	run := observationTestRun(t, "cancellation", ObservationLimits{})
	nativeCancellation := fmt.Errorf("private pull cancellation: %w", context.Canceled)
	base := run.Context(context.Background())
	_, _ = Observe(base, ObservationModel, "answer", func(ctx context.Context) (int, error) {
		consume := func(int) (bool, error) {
			t.Error("cancelled attempt called consume")
			return true, nil
		}
		pre, cancel := context.WithCancel(ctx)
		cancel()
		err := ObserveProviderStream(pre, func(context.Context) (ProviderStream[int], error) {
			t.Error("cancelled attempt called open")
			return ProviderStream[int]{}, nil
		}, consume)
		if err != context.Canceled {
			t.Errorf("pre-open cancellation = %v", err)
		}

		active, cancel := context.WithCancel(ctx)
		defer cancel()
		pulling, done := make(chan struct{}), make(chan error, 1)
		var closes int
		go func() {
			done <- ObserveProviderStream(active, func(context.Context) (ProviderStream[int], error) {
				return ProviderStream[int]{
					Pull: func(ctx context.Context) (int, StreamChunkMetadata, error) {
						close(pulling)
						<-ctx.Done()
						return 0, StreamChunkMetadata{}, nativeCancellation
					},
					Close: func() error { closes++; return errors.New("private secondary failure") },
				}, nil
			}, consume)
		}()
		<-pulling
		cancel()
		if err := <-done; err != nativeCancellation || closes != 1 {
			t.Errorf("native cancellation changed or close count = %d", closes)
		}
		return 0, nil
	})
	body, _ := run.Snapshot()
	events := observationTestEvents(t, body)
	if len(events) != 3 || events[0].Status != "cancelled" || events[1].Status != "cancelled" {
		t.Fatalf("unexpected cancellation status: %s", body)
	}
}

func TestProviderStreamPreservesUninspectableError(t *testing.T) {
	run := observationTestRun(t, "stream", ObservationLimits{})
	nativeErr := &uninspectableObservationError{}
	_, _ = Observe(run.Context(context.Background()), ObservationModel, "answer", func(ctx context.Context) (int, error) {
		err := ObserveProviderStream(ctx, func(context.Context) (ProviderStream[int], error) {
			return ProviderStream[int]{}, nativeErr
		}, func(int) (bool, error) { return true, nil })
		if err != nativeErr {
			t.Error("observer changed the native error")
		}
		return 0, nil
	})
	body, _ := run.Snapshot()
	events := observationTestEvents(t, body)
	if len(events) != 2 || events[0].Status != "error" {
		t.Fatalf("unexpected error status: %s", body)
	}
}

func TestProviderStreamTerminalRequiresActiveModel(t *testing.T) {
	run := observationTestRun(t, "stream", ObservationLimits{})
	pulling, release := make(chan struct{}), make(chan struct{})
	done := make(chan error, 1)
	_, _ = Observe(run.Context(context.Background()), ObservationModel, "answer", func(ctx context.Context) (int, error) {
		go func() {
			done <- ObserveProviderStream(ctx, func(context.Context) (ProviderStream[int], error) {
				return ProviderStream[int]{Pull: func(context.Context) (int, StreamChunkMetadata, error) {
					close(pulling)
					<-release
					return 0, StreamChunkMetadata{}, io.EOF
				}}, nil
			}, func(int) (bool, error) { return true, nil })
		}()
		<-pulling
		return 0, nil
	})
	close(release)
	if err := <-done; err != nil {
		t.Fatal("expired observation changed the provider result")
	}
	body, loss := run.Snapshot()
	events := observationTestEvents(t, body)
	if len(events) != 1 || events[0].Kind != "model" || loss != (ObservationLoss{Invalid: 1}) {
		t.Fatalf("late provider terminal event was admitted: %s %+v", body, loss)
	}
}
