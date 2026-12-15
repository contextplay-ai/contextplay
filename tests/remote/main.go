// Test bridge. No credentials on the command line or in diagnostics.
package main

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"os"
	"time"

	cp "contextplay.dev/sdk/go-client"
)

func main() {
	c, err := cp.New(os.Args[1])
	if err != nil {
		panic(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	ctx = c.WithScope(ctx, "studio", os.Getenv("TEST_TOKEN"))
	data, err := io.ReadAll(os.Stdin)
	if err != nil {
		panic(err)
	}
	key, tag, id := os.Getenv("TEST_KEY"), os.Getenv("TEST_TAG"), os.Args[3]
	var result cp.Response
	switch os.Args[2] {
	case "workspace":
		result, err = c.Workspace(ctx)
	case "draft":
		result, err = c.Draft(ctx, data, key)
	case "preview":
		result, err = c.Preview(ctx, data, key)
	case "run":
		result, err = c.Run(ctx, data, key)
	case "experiment":
		result, err = c.Experiment(ctx, id)
	case "capture":
		result, err = c.Capture(ctx, data, key)
	case "invocation":
		result, err = c.Invocation(ctx, id)
	case "version":
		result, err = c.Version(ctx, data, key)
	case "evaluate":
		result, err = c.Evaluate(ctx, data, key)
	case "enqueueWorkflow":
		result, err = c.EnqueueWorkflow(ctx, "research", data, key)
	case "manifest":
		result, err = c.Manifest(ctx)
	case "transition":
		result, err = c.Transition(ctx, data, key, tag)
	case "enqueue":
		result, err = c.Enqueue(ctx, data, key)
	case "job":
		result, err = c.Job(ctx, id)
	case "cancel":
		result, err = c.Cancel(ctx, id, data, key)
	case "workflow":
		result, err = c.Workflow(ctx, "research")
	case "planWorkflow":
		result, err = c.PlanWorkflow(ctx, "research", data, key)
	case "runWorkflow":
		result, err = c.RunWorkflow(ctx, "research", data, key)
	case "observeWorkflow":
		result, err = c.ObserveWorkflow(ctx, "research", data, key)
	case "observedGraph":
		result, err = c.ObservedGraph(ctx, "research", id)
	case "getRun":
		result, err = c.GetRun(ctx, "research", id)
	case "referenceInputs":
		result, err = c.ReferenceInputs(ctx)
	case "referencePreview":
		result, err = c.ReferencePreview(ctx, data, key)
	case "referenceSubmit":
		result, err = c.ReferenceSubmit(ctx, data, key)
	case "referenceStatus":
		result, err = c.ReferenceStatus(ctx, id)
	case "referenceChannel":
		result, err = c.ReferenceChannel(ctx, id)
	case "referenceTransition":
		result, err = c.ReferenceTransition(ctx, id, data, key, tag)
	default:
		panic("unknown test method")
	}
	if err != nil && (result.Status < 300 || errors.Is(err, cp.ErrProtocol)) {
		panic(err)
	}
	if wanted := os.Getenv("TEST_SIGNATURE_EXPECT"); wanted != "" {
		pinnedKey, decodeErr := base64.StdEncoding.DecodeString(os.Getenv("TEST_SIGNATURE_KEY"))
		if decodeErr != nil || result.Signature == "" {
			panic("missing test key or detached signature")
		}
		verified := result.VerifyKitChannel(pinnedKey, os.Getenv("TEST_SIGNATURE_TENANT"),
			os.Getenv("TEST_SIGNATURE_PROJECT")) == nil
		if verified != (wanted == "valid") {
			panic("unexpected kit signature verification result")
		}
	}
	fmt.Printf("%d\t%s\n%s", result.Status, result.ETag, result.Body)
}
