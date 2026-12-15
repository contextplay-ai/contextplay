// Exercise pull-stream observation with a synthetic provider and no network.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"

	cp "contextplay.dev/sdk/go-client"
)

type nativeChunk struct {
	text         string
	toolFragment string
	partIndex    int
}

var fixture = []*nativeChunk{
	{text: "synthetic answer", partIndex: 0},
	{toolFragment: "private fragment one", partIndex: 1},
	{toolFragment: "private fragment two", partIndex: 1},
}

var providerFailure = errors.New("synthetic provider failure")

func main() {
	mode := "complete"
	if len(os.Args) > 2 {
		fatal(errors.New("usage: stream [complete|early|gap|missing|cancel|failure|retry]"))
	}
	if len(os.Args) == 2 {
		mode = os.Args[1]
	}
	switch mode {
	case "complete", "early", "gap", "missing", "cancel", "failure", "retry":
	default:
		fatal(errors.New("choose complete, early, gap, missing, cancel, failure, or retry"))
	}

	run, err := cp.NewObservationRun("stream-demo", cp.ObservationLimits{})
	if err != nil {
		fatal(err)
	}
	_, err = cp.Observe(run.Context(context.Background()), cp.ObservationModel, "answer",
		func(ctx context.Context) (struct{}, error) {
			if mode == "retry" {
				if err := exercise(ctx, "failure"); err != nil {
					return struct{}{}, err
				}
				return struct{}{}, exercise(ctx, "complete")
			}
			return struct{}{}, exercise(ctx, mode)
		})
	if err != nil {
		fatal(err)
	}
	body, loss := run.Snapshot()
	if len(body) == 0 || loss != (cp.ObservationLoss{}) {
		fatal(errors.New("expected a complete metadata batch"))
	}
	if _, err := os.Stdout.Write(append(body, '\n')); err != nil {
		fatal(err)
	}
}

func exercise(ctx context.Context, mode string) error {
	attempt, cancel := context.WithCancel(ctx)
	defer cancel()
	pulls, delivered, closes := 0, 0, 0
	err := cp.ObserveProviderStream(attempt, func(context.Context) (cp.ProviderStream[*nativeChunk], error) {
		return cp.ProviderStream[*nativeChunk]{
			Pull: func(context.Context) (*nativeChunk, cp.StreamChunkMetadata, error) {
				index := pulls
				pulls++
				switch {
				case mode == "failure" && index == 1:
					return nil, cp.StreamChunkMetadata{}, providerFailure
				case index == len(fixture):
					return nil, cp.StreamChunkMetadata{}, io.EOF
				}
				sequence := uint64(index + 1)
				if mode == "gap" && index > 0 {
					sequence++
				}
				return fixture[index], cp.StreamChunkMetadata{
					Sequence: sequence, Final: index == len(fixture)-1 && mode != "missing",
				}, nil
			},
			Close: func() error {
				closes++
				return nil
			},
		}, nil
	}, func(chunk *nativeChunk) (bool, error) {
		if delivered >= len(fixture) || chunk != fixture[delivered] {
			return false, errors.New("native chunk identity changed")
		}
		delivered++
		if mode == "cancel" {
			cancel()
		}
		return mode != "early", nil
	})

	wantDelivered, wantPulls := len(fixture), len(fixture)+1
	var wantErr error
	switch mode {
	case "early", "cancel":
		wantDelivered, wantPulls = 1, 1
		if mode == "cancel" {
			wantErr = context.Canceled
		}
	case "failure":
		wantDelivered, wantPulls = 1, 2
		wantErr = providerFailure
	}
	if err != wantErr || closes != 1 || delivered != wantDelivered || pulls != wantPulls {
		return fmt.Errorf("unexpected %s stream result or lifecycle", mode)
	}
	return nil
}

func fatal(err error) {
	fmt.Fprintln(os.Stderr, err)
	os.Exit(1)
}
