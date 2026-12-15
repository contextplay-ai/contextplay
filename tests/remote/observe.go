// Test driver for opt-in native Go observation of offline callbacks.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/netip"
	"net/url"
	"os"
	"strings"
	"time"

	cp "contextplay.dev/sdk/go-client"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run() error {
	if len(os.Args) != 3 {
		return errors.New("usage: observe LOOPBACK_ORIGIN RUN_ID")
	}
	origin, err := url.Parse(os.Args[1])
	if err != nil || origin.Scheme != "http" || !loopbackHost(origin.Hostname()) {
		return errors.New("observation test requires an HTTP loopback origin")
	}
	token, key := os.Getenv("TEST_TOKEN"), os.Getenv("TEST_KEY")
	if token == "" || strings.TrimSpace(key) == "" {
		return errors.New("observation test requires scoped test credentials")
	}
	client, err := cp.New(os.Args[1])
	if err != nil {
		return err
	}
	run, err := cp.NewObservationRun(os.Args[2], cp.ObservationLimits{})
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	ctx = client.WithScope(ctx, "studio", token)

	var calls int
	answer, err := cp.Observe(run.Context(ctx), cp.ObservationAgent, "writer", func(ctx context.Context) (string, error) {
		fact, err := cp.Observe(ctx, cp.ObservationTool, "lookup", func(context.Context) (string, error) {
			return "synthetic fact", nil
		})
		if err != nil {
			return "", err
		}
		return cp.Observe(ctx, cp.ObservationModel, "answer", func(ctx context.Context) (string, error) {
			unavailable := errors.New("synthetic provider unavailable before dispatch")
			provider := func(context.Context) (string, error) {
				calls++
				if calls == 1 {
					return "", unavailable
				}
				return "answer from " + fact, nil
			}
			answer, err := cp.ObserveProvider(ctx, provider)
			if err == unavailable {
				return cp.ObserveProvider(ctx, provider)
			}
			return answer, err
		})
	})
	if err != nil || answer != "answer from synthetic fact" || calls != 2 {
		return errors.New("unexpected observation fixture result")
	}
	batch, loss := run.Snapshot()
	if len(batch) == 0 || loss != (cp.ObservationLoss{}) {
		return errors.New("incomplete observation fixture")
	}
	response, err := client.ObserveWorkflow(ctx, "research", batch, key)
	if err != nil {
		return err
	}
	var acknowledgement struct {
		Accepted  int      `json:"accepted"`
		Duplicate int      `json:"duplicate"`
		Graphs    []string `json:"graphs"`
	}
	err = json.Unmarshal(response.Body, &acknowledgement)
	if err != nil || acknowledgement.Accepted != 5 || acknowledgement.Duplicate != 0 ||
		len(acknowledgement.Graphs) != 1 || acknowledgement.Graphs[0] != os.Args[2] {
		return errors.New("unexpected observation collection acknowledgement")
	}
	_, err = os.Stdout.Write(batch)
	return err
}

func loopbackHost(host string) bool {
	ip, err := netip.ParseAddr(host)
	return err == nil && ip.Unmap().IsLoopback() || strings.EqualFold(host, "localhost")
}
