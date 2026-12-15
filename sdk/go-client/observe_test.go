package contextplay

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
)

func observationTestRun(t *testing.T, id string, limits ObservationLimits) *ObservationRun {
	t.Helper()
	run, err := NewObservationRun(id, limits)
	if err != nil {
		t.Fatal(err)
	}
	return run
}

func observationTestEvents(t *testing.T, body []byte) []observationEvent {
	t.Helper()
	var batch struct{ Events []observationEvent }
	if err := json.Unmarshal(body, &batch); err != nil {
		t.Fatal(err)
	}
	return batch.Events
}

func TestObservationNestedCallbacksAndProviderRetries(t *testing.T) {
	run := observationTestRun(t, "run-42", ObservationLimits{})
	ctx := run.Context(context.Background())
	failure := errors.New("fixture exception contains private text")
	var calls int
	answer, err := Observe(ctx, ObservationAgent, "writer", func(ctx context.Context) (string, error) {
		fact, err := Observe(ctx, ObservationTool, "lookup", func(context.Context) (string, error) {
			return "private fixture fact", nil
		})
		if err != nil {
			return "", err
		}
		return Observe(ctx, ObservationModel, "answer", func(ctx context.Context) (string, error) {
			result, err := ObserveProvider(ctx, func(context.Context) (string, error) {
				calls++
				return "partial result", failure
			})
			if err != failure || result != "partial result" {
				t.Errorf("provider result or error changed")
			}
			return ObserveProvider(ctx, func(context.Context) (string, error) {
				calls++
				return "answer: " + fact, nil
			})
		})
	})
	if answer != "answer: private fixture fact" || err != nil || calls != 2 {
		t.Fatalf("unexpected callback result, error or attempts")
	}
	body, loss := run.Snapshot()
	if loss != (ObservationLoss{}) {
		t.Fatalf("unexpected loss %+v", loss)
	}
	if bytes.Contains(body, []byte("private")) || bytes.Contains(body, []byte("partial result")) {
		t.Fatal("batch contains a callback value or exception message")
	}
	events := observationTestEvents(t, body)
	if len(events) != 5 {
		t.Fatalf("events = %d", len(events))
	}
	tool, first, second, model, agent := events[0], events[1], events[2], events[3], events[4]
	if agent.ParentID != "" || !reflect.DeepEqual(agent.Path, []string{"writer"}) ||
		tool.ParentID != agent.InvocationID || !reflect.DeepEqual(tool.Path, []string{"writer", "lookup"}) ||
		model.ParentID != agent.InvocationID || !reflect.DeepEqual(model.Path, []string{"writer", "answer"}) {
		t.Fatal("incorrect nested scope")
	}
	ids := make(map[string]bool)
	for _, event := range events {
		if event.Format != 1 || event.RunID != "run-42" || event.Framework != "go" ||
			event.Fidelity != "metadata" || ids[event.ID] || event.ID == event.InvocationID {
			t.Fatal("incorrect event identity or metadata")
		}
		ids[event.ID] = true
	}
	for _, event := range []observationEvent{agent, tool, model} {
		if event.Status != "complete" || event.Boundary != "framework_hook" || event.Attempt != 0 {
			t.Fatal("incorrect terminal hook")
		}
	}
	for _, event := range []observationEvent{first, second} {
		if event.Kind != "provider" || event.ParentID != model.ParentID ||
			event.InvocationID != model.InvocationID ||
			event.Boundary != "client_request" || !reflect.DeepEqual(event.Path, model.Path) {
			t.Fatal("provider scope differs from model scope")
		}
	}
	if first.Attempt != 1 || first.Status != "error" || second.Attempt != 2 || second.Status != "complete" {
		t.Fatal("incorrect provider attempts")
	}
	body[0] = 'x'
	next, _ := run.Snapshot()
	if next[0] != '{' || !reflect.DeepEqual(observationTestEvents(t, next), events) {
		t.Fatal("snapshot aliases recorder bytes")
	}
}

func TestObservationConcurrentScopesAndAttempts(t *testing.T) {
	ctx := context.Background()
	left := observationTestRun(t, "left", ObservationLimits{})
	right := observationTestRun(t, "right", ObservationLimits{})
	ctxs := []context.Context{left.Context(ctx), right.Context(ctx)}
	var workers sync.WaitGroup
	for side, current := range ctxs {
		for job := range 20 {
			workers.Add(1)
			go func() {
				defer workers.Done()
				label := fmt.Sprintf("side-%d-job-%d", side, job)
				_, err := Observe(current, ObservationAgent, label, func(child context.Context) (int, error) {
					return Observe(child, ObservationTool, "tool", func(context.Context) (int, error) {
						return job, nil
					})
				})
				if err != nil {
					t.Errorf("unexpected callback error: %v", err)
				}
			}()
		}
	}
	for range 10 {
		if body, _ := left.Snapshot(); body != nil && !json.Valid(body) {
			t.Fatal("concurrent snapshot is invalid")
		}
		if body, _ := right.Snapshot(); body != nil && !json.Valid(body) {
			t.Fatal("concurrent snapshot is invalid")
		}
	}
	workers.Wait()
	ids := make(map[string]bool)
	for side, run := range []*ObservationRun{left, right} {
		body, loss := run.Snapshot()
		events := observationTestEvents(t, body)
		if loss != (ObservationLoss{}) || len(events) != 40 {
			t.Fatalf("unexpected concurrent counts %d, %+v", len(events), loss)
		}
		roots := make(map[string]string)
		for _, event := range events {
			if event.RunID != run.runID || ids[event.ID] ||
				!strings.HasPrefix(event.Path[0], fmt.Sprintf("side-%d-", side)) {
				t.Fatal("concurrent scopes or identities were mixed")
			}
			ids[event.ID] = true
			if event.Kind == "agent" {
				roots[event.InvocationID] = event.Path[0]
			}
		}
		for _, event := range events {
			if event.Kind == "tool" && roots[event.ParentID] != event.Path[0] {
				t.Fatal("tool attached to the wrong concurrent root")
			}
		}
	}

	attempts := observationTestRun(t, "ordering", ObservationLimits{})
	_, _ = Observe(attempts.Context(ctx), ObservationModel, "model", func(ctx context.Context) (int, error) {
		entered, release, done := make(chan struct{}), make(chan struct{}), make(chan struct{})
		go func() {
			defer close(done)
			_, _ = ObserveProvider(ctx, func(context.Context) (int, error) {
				close(entered)
				<-release
				return 1, nil
			})
		}()
		<-entered
		result, err := ObserveProvider(ctx, func(context.Context) (int, error) { return 2, nil })
		close(release)
		<-done
		return result, err
	})
	body, _ := attempts.Snapshot()
	events := observationTestEvents(t, body)
	if len(events) != 3 || events[0].Attempt != 2 || events[1].Attempt != 1 || events[2].Attempt != 0 {
		t.Fatal("attempt numbers do not reflect entry order")
	}
}

func TestObservationPreservesCancellationPanicsAndScope(t *testing.T) {
	run := observationTestRun(t, "termination", ObservationLimits{})
	ctx := run.Context(context.Background())
	cancelled := fmt.Errorf("test cancellation: %w", context.Canceled)
	var saved context.Context
	const partial = 99
	callback := func(ctx context.Context) (int, error) {
		saved = ctx
		return partial, cancelled
	}
	deadlineCtx, cancel := context.WithCancel(ctx)
	cancel()
	result, err := Observe(deadlineCtx, ObservationTool, "cancelled-tool", callback)
	if result != partial || err != cancelled || saved.Err() != context.Canceled {
		t.Fatal("observer altered the cancellation, result or error identity")
	}
	marker := &struct{ text string }{"private panic value"}
	func() {
		defer func() {
			if value := recover(); value != marker {
				t.Errorf("panic identity changed")
			}
		}()
		_, _ = Observe(ctx, ObservationAgent, "panics", func(context.Context) (int, error) {
			panic(marker)
		})
	}()
	_, _ = Observe(saved, ObservationTool, "stale", callback)
	_, _ = ObserveProvider(ctx, callback)
	_, _ = Observe(ctx, ObservationTask, "sibling", callback)
	_, _ = Observe(context.Background(), ObservationTask, "unobserved", callback)
	uninspectable := &uninspectableObservationError{}
	result, err = Observe(ctx, ObservationTask, "custom-error", func(context.Context) (int, error) {
		return partial, uninspectable
	})
	if result != partial || err != uninspectable {
		t.Fatal("observer altered the result or identity of a custom error")
	}
	body, loss := run.Snapshot()
	events := observationTestEvents(t, body)
	if loss.Invalid != 2 || len(events) != 4 ||
		events[0].Status != "cancelled" || events[1].Status != "error" ||
		events[2].Status != "cancelled" || events[2].ParentID != "" || events[3].Status != "error" ||
		bytes.Contains(body, []byte("private")) || bytes.Contains(body, []byte("test cancellation")) {
		t.Fatal("incorrect termination or scope observation")
	}
}

type uninspectableObservationError struct{}

func (*uninspectableObservationError) Error() string { panic("private error text") }
func (*uninspectableObservationError) Is(error) bool { panic("private error matcher") }

func TestObservationLimitsAndPrivateLabels(t *testing.T) {
	for _, id := range []string{"", ".hidden", "group/run", "account:run", "SK-secret", "run.AIzaSample", strings.Repeat("a", 129)} {
		if _, err := NewObservationRun(id, ObservationLimits{}); !errors.Is(err, ErrInvalidRequest) {
			t.Errorf("invalid run ID passed validation")
		}
	}
	for _, limits := range []ObservationLimits{
		{MaxEvents: -1}, {MaxEvents: 129}, {MaxBytes: 12}, {MaxBytes: maxObservationBytes + 1},
	} {
		if _, err := NewObservationRun("limits", limits); !errors.Is(err, ErrInvalidRequest) {
			t.Errorf("invalid limits passed validation")
		}
	}
	bytesLimited := observationTestRun(t, "bytes", ObservationLimits{MaxBytes: 600})
	eventsLimited := observationTestRun(t, "events", ObservationLimits{MaxEvents: 1})
	noop := func(context.Context) (int, error) { return 1, nil }
	for _, run := range []*ObservationRun{bytesLimited, eventsLimited} {
		ctx := run.Context(context.Background())
		if body, loss := run.Snapshot(); body != nil || loss != (ObservationLoss{}) {
			t.Fatal("empty run exposed a batch")
		}
		_, _ = Observe(ctx, ObservationTool, "fits", noop)
		for range 3 {
			result, err := Observe(ctx, ObservationTool, strings.Repeat("a", 128), noop)
			if result != 1 || err != nil {
				t.Fatal("capture limits changed callback behavior")
			}
		}
		body, loss := run.Snapshot()
		if len(body) > run.maxBytes || len(observationTestEvents(t, body)) != 1 ||
			loss.ByteLimit+loss.EventLimit != 3 {
			t.Fatalf("incorrect limit or drop totals: bytes=%d loss=%+v", len(body), loss)
		}
		_, _ = Observe(ctx, ObservationTool, strings.Repeat("a", 128), noop)
		next, increased := run.Snapshot()
		if !bytes.Equal(body, next) || increased.ByteLimit+increased.EventLimit != 4 {
			t.Fatal("limits drained events or reset the loss counters")
		}
	}
	limited := observationTestRun(t, "event-cap", ObservationLimits{})
	ctx := limited.Context(context.Background())
	for range 129 {
		_, _ = Observe(ctx, ObservationTool, "tool", noop)
	}
	body, loss := limited.Snapshot()
	if loss.EventLimit != 1 || len(observationTestEvents(t, body)) != maxObservationEvents {
		t.Fatal("default run exceeded maximum event count")
	}

	private := observationTestRun(t, "private", ObservationLimits{})
	ctx = private.Context(context.Background())
	for _, label := range []string{"account/SK-secret", "label:AIzaSynthetic", "with whitespace", "nonascii-↯", strings.Repeat("a", 129)} {
		_, _ = Observe(ctx, ObservationAgent, label, func(ctx context.Context) (int, error) {
			return Observe(ctx, ObservationTool, "child", noop)
		})
	}
	var deep func(context.Context) (int, error)
	depth := 0
	deep = func(ctx context.Context) (int, error) {
		depth++
		if depth == maxObservationDepth+1 {
			return 1, nil
		}
		return Observe(ctx, ObservationTask, "task", deep)
	}
	_, _ = Observe(ctx, ObservationTask, "task", deep)
	body, loss = private.Snapshot()
	events := observationTestEvents(t, body)
	if loss.Invalid != 11 || len(events) != maxObservationDepth || len(events[0].Path) != maxObservationDepth {
		t.Fatal("invalid observations leaked a path or its descendants")
	}
}
