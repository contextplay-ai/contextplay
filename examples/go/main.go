// Run the museum lessons with synthetic callbacks and local observation.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	cp "contextplay.dev/sdk/go-client"
)

const orbitFact = "Orbit opens at 10:30 in Hall B."

type museum struct {
	catalog      map[string]string
	catalogReads int
	staged       string
}

type lessonResult struct {
	Lesson         string          `json:"lesson"`
	Answer         string          `json:"answer"`
	CatalogReads   int             `json:"catalog_reads"`
	MessagesStaged int             `json:"messages_staged"`
	Events         json.RawMessage `json:"events"`
}

func main() {
	result, err := run(os.Args[1:])
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(result)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(args []string) (lessonResult, error) {
	lesson := "team"
	if len(args) > 1 {
		return lessonResult{}, errors.New("usage: main.go [prompt|chain|tools|team]")
	}
	if len(args) == 1 {
		lesson = args[0]
	}
	runID := fmt.Sprintf("museum-%d", time.Now().UnixNano())
	observation, err := cp.NewObservationRun(runID, cp.ObservationLimits{})
	if err != nil {
		return lessonResult{}, err
	}
	ctx := observation.Context(context.Background())
	session := museum{catalog: map[string]string{"Orbit": orbitFact}}
	var answer string
	switch lesson {
	case "prompt":
		answer, err = writeAnswer(ctx, orbitFact)
	case "chain":
		var fact string
		fact, err = research(ctx, orbitFact)
		if err == nil {
			answer, err = writeAnswer(ctx, fact)
		}
	case "tools":
		var fact string
		fact, err = session.readCatalog(ctx)
		if err == nil {
			answer, err = writeAnswer(ctx, fact)
		}
	case "team":
		answer, err = session.team(ctx)
	default:
		return lessonResult{}, errors.New("choose prompt, chain, tools, or team")
	}
	if err != nil {
		return lessonResult{}, err
	}

	batch, loss := observation.Snapshot()
	if len(batch) == 0 || loss != (cp.ObservationLoss{}) {
		return lessonResult{}, errors.New("museum observation is incomplete")
	}
	var snapshot struct {
		Events json.RawMessage `json:"events"`
	}
	if err := json.Unmarshal(batch, &snapshot); err != nil {
		return lessonResult{}, err
	}
	result := lessonResult{Lesson: lesson, Answer: answer, CatalogReads: session.catalogReads, Events: snapshot.Events}
	if session.staged != "" {
		result.MessagesStaged = 1
	}
	return result, nil
}

func (session *museum) readCatalog(ctx context.Context) (string, error) {
	return cp.Observe(ctx, cp.ObservationTool, "catalog", func(context.Context) (string, error) {
		session.catalogReads++
		return session.catalog["Orbit"], nil
	})
}

func (session *museum) team(ctx context.Context) (string, error) {
	fact, err := cp.Observe(ctx, cp.ObservationAgent, "researcher", func(ctx context.Context) (string, error) {
		fact, err := session.readCatalog(ctx)
		if err != nil {
			return "", err
		}
		return research(ctx, fact)
	})
	if err != nil {
		return "", err
	}
	return cp.Observe(ctx, cp.ObservationAgent, "guide", func(ctx context.Context) (string, error) {
		answer, err := writeAnswer(ctx, fact)
		if err != nil {
			return "", err
		}
		if session.staged != "" {
			return "", errors.New("a message is already staged")
		}
		session.staged = answer
		return answer, nil
	})
}

func research(ctx context.Context, fact string) (string, error) {
	return localModel(ctx, "research", func() string {
		return strings.TrimSpace(fact)
	})
}

func writeAnswer(ctx context.Context, fact string) (string, error) {
	return localModel(ctx, "answer", func() string {
		return "Today: " + fact
	})
}

// Each lesson supplies a deterministic stand-in for one provider attempt.
func localModel(ctx context.Context, name string, respond func() string) (string, error) {
	return cp.Observe(ctx, cp.ObservationModel, name, func(ctx context.Context) (string, error) {
		return cp.ObserveProvider(ctx, func(context.Context) (string, error) {
			return respond(), nil
		})
	})
}
