package contextplay

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	maxObservationEvents = 128
	maxObservationBytes  = 256 * 1024
	maxObservationDepth  = 24
	observationPrefix    = `{"events":[`
	observationSuffix    = `]}`
	observationOverhead  = len(observationPrefix) + len(observationSuffix)
)

// ObservationKind identifies an application callback boundary.
type ObservationKind string

const (
	ObservationGraph ObservationKind = "graph"
	ObservationAgent ObservationKind = "agent"
	ObservationTask  ObservationKind = "task"
	ObservationTool  ObservationKind = "tool"
	ObservationModel ObservationKind = "model"
)

// ObservationLimits bounds one run's buffer. Zero fields use 128 events and
// 256 KiB, respectively. MaxBytes includes the JSON batch envelope.
type ObservationLimits struct {
	MaxEvents int
	MaxBytes  int
}

// ObservationLoss reports cumulative drops from one run. Counters record
// invalid scopes or labels, event-limit drops, and encoded-size drops.
type ObservationLoss struct {
	Invalid    uint64
	EventLimit uint64
	ByteLimit  uint64
}

// ObservationRun records metadata for one explicitly opted-in application
// run. Its methods are safe for concurrent use. Create it with NewObservationRun.
type ObservationRun struct {
	runID     string
	namespace string
	maxBytes  int
	sequence  atomic.Uint64

	mu           sync.Mutex
	encodedBytes int
	events       [][]byte // Slots are immutable once included in count.
	count        atomic.Uint32
	invalid      atomic.Uint64
	eventLimit   atomic.Uint64
	byteLimit    atomic.Uint64
}

type observationEvent struct {
	Format       int                       `json:"format"`
	ID           string                    `json:"id"`
	RunID        string                    `json:"run_id"`
	InvocationID string                    `json:"invocation_id"`
	Attempt      uint16                    `json:"attempt"`
	Framework    string                    `json:"framework"`
	Kind         string                    `json:"kind"`
	Boundary     string                    `json:"boundary"`
	Fidelity     string                    `json:"fidelity"`
	Path         []string                  `json:"path"`
	Status       string                    `json:"status"`
	ParentID     string                    `json:"parent_id,omitempty"`
	DurationMS   uint32                    `json:"duration_ms"`
	Stream       *observationStreamSummary `json:"stream,omitempty"`
}

type observationInvocation struct {
	id       string
	parentID string
	path     []string
	kind     ObservationKind
	closed   atomic.Bool
	attempts atomic.Uint64
}

type observationScope struct {
	run        *ObservationRun
	invocation *observationInvocation
	suppressed bool
}

type observationScopeKey struct{}

// NewObservationRun creates an in-memory recorder. Supply a fresh,
// non-sensitive run identifier using letters, digits, dots, hyphens or
// underscores. It must start with a letter or digit and be at most 128 bytes.
func NewObservationRun(runID string, limits ObservationLimits) (*ObservationRun, error) {
	if !observationLabel(runID) || !segment(runID, false) {
		return nil, ErrInvalidRequest
	}
	if limits.MaxEvents == 0 {
		limits.MaxEvents = maxObservationEvents
	}
	if limits.MaxBytes == 0 {
		limits.MaxBytes = maxObservationBytes
	}
	if limits.MaxEvents < 1 || limits.MaxEvents > maxObservationEvents ||
		limits.MaxBytes < observationOverhead || limits.MaxBytes > maxObservationBytes {
		return nil, ErrInvalidRequest
	}
	var namespace [16]byte
	if _, err := rand.Read(namespace[:]); err != nil {
		return nil, errors.New("contextplay: could not initialize observation identity")
	}
	return &ObservationRun{
		runID:        runID,
		namespace:    "go-" + hex.EncodeToString(namespace[:]) + "-",
		maxBytes:     limits.MaxBytes,
		encodedBytes: observationOverhead,
		events:       make([][]byte, limits.MaxEvents),
	}, nil
}

// Context attaches the run's root scope to a child of ctx. Pass the child
// into application callbacks and goroutines to propagate the run and ancestry.
func (run *ObservationRun) Context(ctx context.Context) context.Context {
	return context.WithValue(ctx, observationScopeKey{}, observationScope{run: run})
}

// Observe invokes callback once and records its terminal metadata when ctx
// carries an observation run. Use static, non-sensitive labels. The callback
// receives a child context with this invocation as its observation parent.
func Observe[T any](
	ctx context.Context,
	kind ObservationKind,
	label string,
	callback func(context.Context) (T, error),
) (T, error) {
	scope := getObservationScope(ctx)
	if scope.run == nil {
		return callback(ctx)
	}
	switch kind {
	case ObservationGraph, ObservationAgent, ObservationTask, ObservationTool, ObservationModel:
	default:
		return dropObservation(ctx, scope, callback)
	}
	parent := scope.invocation
	if scope.suppressed || !observationLabel(label) ||
		(parent != nil && (parent.closed.Load() || len(parent.path) >= maxObservationDepth)) {
		return dropObservation(ctx, scope, callback)
	}
	invocation := &observationInvocation{
		id:   scope.run.nextID(),
		path: []string{label},
		kind: kind,
	}
	if parent != nil {
		invocation.path = make([]string, len(parent.path)+1)
		copy(invocation.path, parent.path)
		invocation.path[len(parent.path)] = label
		invocation.parentID = parent.id
	}
	child := context.WithValue(ctx, observationScopeKey{}, observationScope{
		run: scope.run, invocation: invocation,
	})
	defer invocation.closed.Store(true)
	return callObserved(child, scope.run, invocation, string(kind), "framework_hook", 0, nil, callback)
}

// ObserveProvider invokes one existing provider attempt. Inside a model
// callback, attempts share the model's identity, path and parent. Attempt
// numbers increase in entry order. The application decides whether to retry.
func ObserveProvider[T any](ctx context.Context, callback func(context.Context) (T, error)) (T, error) {
	return observeProvider(ctx, nil, callback)
}

func observeProvider[T any](ctx context.Context, stream *observationStream, callback func(context.Context) (T, error)) (T, error) {
	scope := getObservationScope(ctx)
	if scope.run == nil {
		return callback(ctx)
	}
	model := scope.invocation
	if model == nil || model.kind != ObservationModel || model.closed.Load() {
		return dropObservation(ctx, scope, callback)
	}
	number := model.attempts.Add(1)
	if number > 65535 {
		return dropObservation(ctx, scope, callback)
	}
	return callObserved(ctx, scope.run, model, "provider", "client_request", uint16(number), stream, callback)
}

// Snapshot returns a detached JSON batch and the current cumulative loss
// counters. A run with no recorded events returns a nil body. Taking snapshots
// neither drains events nor sends them. Join application goroutines before
// taking the final snapshot.
func (run *ObservationRun) Snapshot() ([]byte, ObservationLoss) {
	count := int(run.count.Load())
	loss := ObservationLoss{
		Invalid:    run.invalid.Load(),
		EventLimit: run.eventLimit.Load(),
		ByteLimit:  run.byteLimit.Load(),
	}
	if count == 0 {
		return nil, loss
	}
	events := run.events[:count]
	size := observationOverhead + count - 1
	for _, event := range events {
		size += len(event)
	}
	body := make([]byte, 0, size)
	body = append(body, observationPrefix...)
	for i, event := range events {
		if i != 0 {
			body = append(body, ',')
		}
		body = append(body, event...)
	}
	return append(body, observationSuffix...), loss
}

func getObservationScope(ctx context.Context) observationScope {
	if ctx == nil {
		return observationScope{}
	}
	scope, _ := ctx.Value(observationScopeKey{}).(observationScope)
	return scope
}

func observationLabel(value string) bool {
	if len(value) == 0 || len(value) > 128 || !alphanumeric(value[0]) {
		return false
	}
	for i := 0; i < len(value); i++ {
		if !alphanumeric(value[i]) && !strings.ContainsRune("._:/@-", rune(value[i])) {
			return false
		}
	}
	lower := strings.ToLower(value)
	for i := 0; i < len(lower); i++ {
		if (i == 0 || !alphanumeric(lower[i-1])) &&
			(strings.HasPrefix(lower[i:], "sk-") || strings.HasPrefix(lower[i:], "aiza")) {
			return false
		}
	}
	return true
}

func dropObservation[T any](
	ctx context.Context, scope observationScope, callback func(context.Context) (T, error),
) (T, error) {
	scope.run.invalid.Add(1)
	if !scope.suppressed {
		ctx = context.WithValue(ctx, observationScopeKey{}, observationScope{
			run: scope.run, suppressed: true,
		})
	}
	return callback(ctx)
}

func callObserved[T any](
	ctx context.Context,
	run *ObservationRun,
	invocation *observationInvocation,
	kind, boundary string,
	attempt uint16,
	stream *observationStream,
	callback func(context.Context) (T, error),
) (T, error) {
	start := time.Now()
	status := "error"
	defer func() {
		var summary *observationStreamSummary
		if stream != nil {
			if invocation.closed.Load() {
				run.invalid.Add(1)
				return
			}
			status = stream.status
			summary = &stream.summary
		}
		run.record(observationEvent{
			Format: 1, ID: run.nextID(), RunID: run.runID, InvocationID: invocation.id,
			Attempt: attempt, Framework: "go", Kind: kind, Boundary: boundary,
			Fidelity: "metadata", Path: invocation.path, Status: status,
			ParentID: invocation.parentID, DurationMS: uint32(min(time.Since(start).Milliseconds(), 86_400_000)),
			Stream: summary,
		})
	}()
	result, err := callback(ctx)
	if stream != nil {
		return result, err
	}
	switch {
	case err == nil:
		status = "complete"
	case observationCancelled(ctx, err):
		status = "cancelled"
	}
	return result, err
}

func observationCancelled(ctx context.Context, err error) (cancelled bool) {
	// A custom Is or Unwrap method on a returned error can panic. Keep the
	// callback's error and use the default error classification in that case.
	defer func() { recover() }()
	return ctx.Err() != nil || errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded)
}

func (run *ObservationRun) nextID() string {
	return run.namespace + strconv.FormatUint(run.sequence.Add(1), 36)
}

func (run *ObservationRun) record(event observationEvent) {
	// Only the fixed metadata type reaches this encoder. No application values
	// or custom JSON marshalers participate.
	encoded, err := json.Marshal(event)
	if err != nil {
		run.invalid.Add(1)
		return
	}
	run.mu.Lock()
	defer run.mu.Unlock()
	count := int(run.count.Load())
	if count == len(run.events) {
		run.eventLimit.Add(1)
		return
	}
	size := len(encoded)
	if count != 0 {
		size++
	}
	if size > run.maxBytes-run.encodedBytes {
		run.byteLimit.Add(1)
		return
	}
	run.events[count] = encoded
	run.encodedBytes += size
	run.count.Store(uint32(count + 1))
}
