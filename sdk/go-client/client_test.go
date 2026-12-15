package contextplay

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func testClient(t *testing.T, base string) *Client {
	t.Helper()
	client, err := New(base)
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func TestOverlappingDraftScopesFinishInReverseOrder(t *testing.T) {
	const count = 50
	const prefix = "/v1/projects/"
	type result struct {
		index    int
		response Response
		err      error
	}
	arrived := make(chan int, count)
	finished := make(chan result, count)
	bodies := make([][]byte, count)
	releases := make([]chan struct{}, count)
	cancels := make([]context.CancelFunc, count)
	for i := 0; i < count; i++ {
		bodies[i] = []byte(fmt.Sprintf(" { \"instruction\": \"draft-%d 漢字\", \"value\": null } ", i))
		releases[i] = make(chan struct{})
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		identifier, _, ok := strings.Cut(strings.TrimPrefix(r.URL.Path, prefix), "/")
		i, err := strconv.Atoi(strings.TrimPrefix(identifier, "project."))
		if !ok || err != nil || i < 0 || i >= count || r.Method != http.MethodPost ||
			r.URL.Path != fmt.Sprintf("%sproject.%d/drafts", prefix, i) {
			t.Error("Unexpected test request")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if r.Header.Get("Authorization") != fmt.Sprintf("Bearer fixture-token-%d", i) ||
			r.Header.Get("Idempotency-Key") != fmt.Sprintf("draft-key-%d", i) ||
			r.Header.Get("Content-Type") != "application/json" {
			t.Errorf("Wrong headers for scope %d", i)
		}
		body, err := io.ReadAll(r.Body)
		if err != nil || !bytes.Equal(body, bodies[i]) {
			t.Errorf("Wrong body for scope %d", i)
		}
		arrived <- i
		select {
		case <-r.Context().Done():
		case <-releases[i]:
			w.Header().Set("ETag", fmt.Sprintf(`"draft-%d"`, i))
			_, _ = w.Write(body)
		}
	}))
	defer server.Close()
	client := testClient(t, server.URL+"/")
	defer func() {
		for _, cancel := range cancels {
			cancel()
		}
	}()
	parent := client.WithScope(context.Background(), "outer", "outer-token")
	for i := 0; i < count; i++ {
		scope := client.WithScope(parent, fmt.Sprintf("project.%d", i), fmt.Sprintf("fixture-token-%d", i))
		ctx, cancel := context.WithCancel(scope)
		cancels[i] = cancel
		go func(index int, ctx context.Context) {
			res, err := client.Draft(ctx, bodies[index], fmt.Sprintf("draft-key-%d", index))
			finished <- result{index, res, err}
		}(i, ctx)
	}
	seen := make(map[int]bool, count)
	deadline := time.After(10 * time.Second)
	for len(seen) < count {
		select {
		case i := <-arrived:
			if seen[i] {
				t.Fatalf("Duplicate scope %d", i)
			}
			seen[i] = true
		case <-deadline:
			t.Fatalf("Only %d scopes overlapped", len(seen))
		}
	}
	for i := count - 1; i >= 0; i-- {
		cancel := i == 11 || i == 36
		if cancel {
			cancels[i]()
		} else {
			close(releases[i])
		}
		select {
		case got := <-finished:
			if got.index != i {
				t.Fatalf("Expected completion %d, got %d", i, got.index)
			}
			if cancel {
				if !errors.Is(got.err, context.Canceled) || got.response.Status != 0 {
					t.Fatalf("Cancellation %d was lost: %v", i, got.err)
				}
				continue
			}
			if got.err != nil || got.response.Status != http.StatusOK ||
				!bytes.Equal(got.response.Body, bodies[i]) ||
				got.response.ETag != fmt.Sprintf(`"draft-%d"`, i) {
				t.Fatalf("Draft %d returned another scope's response or an error", i)
			}
		case <-deadline:
			t.Fatalf("Draft %d did not complete", i)
		}
	}
	if got := parent.Value(scopeKey{}).(requestScope); got.project != "outer" || got.token != "outer-token" {
		t.Fatal("Child requests changed the parent scope")
	}
}

func TestInvalidScopeAndHeadersNeverDial(t *testing.T) {
	var calls atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		calls.Add(1)
	}))
	defer server.Close()
	client := testClient(t, server.URL)
	ctx := context.Background()
	good := client.WithScope(ctx, "project", "fixture")
	for _, entry := range []struct {
		scope context.Context
		want  error
	}{
		{ctx, ErrScopeMissing}, {nil, ErrScopeMissing},
		{client.WithScope(nil, "project", "fixture"), ErrScopeMissing},
		{client.WithScope(ctx, "../project", "fixture"), ErrInvalidScope},
		{client.WithScope(ctx, "project", "first\r\nAuthorization: injected"), ErrInvalidScope},
		{client.WithScope(ctx, "project", ""), ErrInvalidScope},
		{client.WithScope(ctx, "two%2fpaths", "fixture"), ErrInvalidScope},
	} {
		if _, err := client.Workspace(entry.scope); !errors.Is(err, entry.want) {
			t.Fatalf("Scope error = %v, want %v", err, entry.want)
		}
	}
	if _, err := client.Preview(good, []byte("{}"), "key\nsecret"); !errors.Is(err, ErrInvalidRequest) {
		t.Fatalf("Malformed key: %v", err)
	}
	for _, match := range []string{`W/"weak"`, "1\r\nsecret", `"x","y"`, "*", "+1"} {
		if _, err := client.Transition(good, []byte("{}"), "key", match); !errors.Is(err, ErrInvalidRequest) {
			t.Fatal("Malformed If-Match did not return ErrInvalidRequest")
		}
	}
	if _, err := client.do(good, http.MethodGet, []string{".."}, nil, "", "", false, 200); !errors.Is(err, ErrInvalidRequest) {
		t.Fatal("Traversal route accepted")
	}
	if _, err := client.do(good, http.MethodGet, []string{"workspace"}, []byte("{}"), "", "", false, 200); !errors.Is(err, ErrInvalidRequest) {
		t.Fatal("GET body accepted")
	}
	if _, err := client.Experiment(good, "one/two"); err == nil {
		t.Fatal("Generated method accepted a dynamic slash")
	}
	if calls.Load() != 0 {
		t.Fatal("Invalid arguments reached the server")
	}
}

func TestSafeOrigins(t *testing.T) {
	for _, value := range []string{
		"http://127.0.0.1:1234", "http://[::1]:1234", "http://localhost:1234", "https://api.example.test/",
	} {
		testClient(t, value)
	}
	for _, value := range []string{
		"", "https://", "ftp://127.0.0.1", "http://example.test", "http://localhost.example.test",
		"http://0.0.0.0:86", "http://[::]:12", "https://user:secret@example.test",
		"https://api.example.test?", "https://api.example.test#", "https://api.example.test/%2E%2E",
		"https://api.example.test/path", "https://api.example.test//", "https://api.example.test:0",
		"https://api.example.test:", "https://api.example.test:70000",
	} {
		if _, err := New(value); !errors.Is(err, ErrInvalidURL) {
			t.Fatal("Unsafe origin accepted or returned an unsanitized error")
		}
	}
}

func TestScopeBelongsToOriginatingClient(t *testing.T) {
	var calls atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		calls.Add(1)
	}))
	defer server.Close()
	client := testClient(t, server.URL)
	other := testClient(t, server.URL)
	ctx := client.WithScope(context.Background(), "project", "fixture")
	if _, err := other.Workspace(ctx); !errors.Is(err, ErrInvalidScope) {
		t.Fatalf("Other client accepted scope: %v", err)
	}
	if calls.Load() != 0 {
		t.Fatal("Other client sent a scoped request")
	}
	dot := client.WithScope(ctx, "project.with.dot", "fixture")
	if !client.referenceProject(ctx) || client.referenceProject(dot) ||
		client.referenceProject(nil) || other.referenceProject(ctx) {
		t.Fatal("Reference project validation failed")
	}
	if _, err := client.Workspace(ctx); err != nil || calls.Load() != 1 {
		t.Fatalf("Originating client did not use its scope: %v", err)
	}
}

func TestPostIsNotReplayedWhenReusedConnectionDrops(t *testing.T) {
	var posts atomic.Int64
	getAddr := make(chan string, 1)
	postAddr := make(chan string, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			getAddr <- r.RemoteAddr
			_, _ = io.WriteString(w, "warm")
			return
		}
		if posts.Add(1) != 1 {
			w.WriteHeader(http.StatusOK)
			return
		}
		body, err := io.ReadAll(r.Body)
		if err != nil || string(body) != "{}" {
			t.Error("Initial POST body was lost")
		}
		postAddr <- r.RemoteAddr
		conn, _, err := http.NewResponseController(w).Hijack()
		if err != nil {
			t.Error("Could not simulate a dropped connection")
			return
		}
		_ = conn.Close()
	}))
	defer server.Close()
	client := testClient(t, server.URL)
	ctx := client.WithScope(context.Background(), "project", "fixture")
	if _, err := client.Workspace(ctx); err != nil {
		t.Fatalf("Failed to warm connection: %v", err)
	}
	if _, err := client.Draft(ctx, []byte("{}"), "drop-fixture"); !errors.Is(err, ErrTransport) {
		t.Fatalf("Expected ambiguous transport failure: %v", err)
	}
	select {
	case address := <-postAddr:
		if address != <-getAddr {
			t.Fatal("POST did not exercise a reused connection")
		}
	default:
		t.Fatal("POST did not reach the server")
	}
	if posts.Load() != 1 {
		t.Fatal("Transport replayed the POST")
	}
}

func TestHTTPResponsesRemainVisibleWithoutLeakingErrors(t *testing.T) {
	var redirected atomic.Int64
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { redirected.Add(1) }))
	defer target.Close()
	private := []byte(`{"code":"FIXTURE_MISS","detail":"private body"}`)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("ETag", `"v1"`)
		switch {
		case strings.HasSuffix(r.URL.Path, "/workspace"):
			w.WriteHeader(202)
			_, _ = w.Write([]byte("unexpected success"))
		case strings.HasSuffix(r.URL.Path, "/manifest"):
			w.Header().Set("Location", target.URL+"/rejected")
			w.WriteHeader(307)
			_, _ = w.Write([]byte("redirect"))
		case strings.HasSuffix(r.URL.Path, "/replays:plan"):
			w.WriteHeader(422)
			_, _ = w.Write(private)
		case strings.HasSuffix(r.URL.Path, "/transitions"):
			if r.Header.Get("If-Match") != `"v1"` {
				t.Error("Strong ETag was altered")
			}
			w.WriteHeader(412)
		default:
			t.Error("Unexpected API path")
		}
	}))
	defer server.Close()
	client := testClient(t, server.URL)
	ctx := client.WithScope(context.Background(), "project", "fixture-bearer")
	res, err := client.Preview(ctx, []byte("{}"), "preview")
	var remote *HTTPError
	if !errors.As(err, &remote) || remote.Status != 422 || res.Status != 422 ||
		res.ETag != `"v1"` || !bytes.Equal(res.Body, private) {
		t.Fatalf("Did not preserve error response: %v", err)
	}
	if strings.Contains(err.Error(), "private") || strings.Contains(err.Error(), server.URL) {
		t.Fatal("HTTP error disclosed request data")
	}
	res, err = client.Workspace(ctx)
	if !errors.Is(err, ErrProtocol) || res.Status != 202 || string(res.Body) != "unexpected success" {
		t.Fatalf("Unexpected 2xx was not identified as a protocol violation: %v", err)
	}
	res, err = client.Manifest(ctx)
	if !errors.As(err, &remote) || res.Status != 307 || string(res.Body) != "redirect" || redirected.Load() != 0 {
		t.Fatalf("Redirect was followed or its response was lost: %v", err)
	}
	res, err = client.Transition(ctx, []byte("{}"), "transition", `"v1"`)
	if !errors.As(err, &remote) || res.Status != 412 {
		t.Fatalf("Strong precursor response was lost: %v", err)
	}
}

func TestResponseLimitAndDeadline(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/workspace") {
			w.Header().Set("Content-Length", strconv.Itoa(maxResponseBytes+1))
			w.WriteHeader(200)
			return
		}
		<-r.Context().Done()
	}))
	defer server.Close()
	client := testClient(t, server.URL)
	ctx := client.WithScope(context.Background(), "project", "token")
	oversized, err := client.Workspace(ctx)
	if !errors.Is(err, ErrResponseTooLarge) || oversized.Status != 200 || oversized.Body != nil {
		t.Fatalf("Did not reject oversized response: %v", err)
	}
	short, cancel := context.WithTimeout(ctx, 50*time.Millisecond)
	defer cancel()
	if _, err := client.Manifest(short); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("Deadline not preserved: %v", err)
	}
}

func TestKitProfileIsPerOperation(t *testing.T) {
	for _, reply := range [][]string{nil, {"wrong-v1"}, {kitContract, kitContract}, {kitContract}} {
		t.Run(fmt.Sprint(reply), func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/v1/projects/studio/experiments/test" {
					t.Error("unexpected route")
				}
				requestProfile := r.Header.Values(contractHeader)
				if len(requestProfile) == 1 && requestProfile[0] == kitContract {
					for _, value := range reply {
						w.Header().Add(contractHeader, value)
					}
					io.WriteString(w, "kit")
					return
				}
				if len(requestProfile) > 0 {
					t.Error("unexpected request profile")
				}
				io.WriteString(w, "live")
			}))
			defer server.Close()
			client := testClient(t, server.URL)
			ctx := client.WithScope(context.Background(), "studio", "fixture-secret")
			reference, err := client.ReferenceStatus(ctx, "test")
			if len(reply) == 1 && reply[0] == kitContract {
				if err != nil || string(reference.Body) != "kit" {
					t.Fatal("valid reference response was rejected", err)
				}
			} else if !errors.Is(err, ErrProtocol) || reference.Status != 0 || len(reference.Body) != 0 {
				t.Fatal("accepted an unnegotiated success", err)
			}
			live, err := client.Experiment(ctx, "test")
			if err != nil || string(live.Body) != "live" {
				t.Fatal("reference profile leaked to live operation", err)
			}
		})
	}
}
