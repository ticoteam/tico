package main

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"

	"github.com/actions/scaleset"
)

func TestOnlyALostMachinesRunIsStartedAgain(t *testing.T) {
	const reclaimed = `[{"message":"The runner has received a shutdown signal. This can happen when"}]`
	for name, c := range map[string]struct {
		result, notes, conclusion string
		attempt, newest           int
		again                     bool
	}{
		"the machine was reclaimed":  {"failed", reclaimed, "failure", 1, 7, true},
		"the tests failed":           {"failed", `[{"message":"Process completed with exit code 1."}]`, "failure", 1, 7, false},
		"the job passed":             {"succeeded", reclaimed, "failure", 1, 7, false},
		"the run was cancelled":      {"failed", reclaimed, "cancelled", 1, 7, false},
		"the third attempt failed":   {"failed", reclaimed, "failure", 3, 7, false},
		"a newer run of that branch": {"failed", reclaimed, "failure", 1, 8, false},
	} {
		var asked []string
		looks := 0
		answer := func(w http.ResponseWriter, text string) { _, _ = io.WriteString(w, text) }
		mux := http.NewServeMux()
		mux.HandleFunc("GET /repos/acme/app/actions/runs/7/jobs", func(w http.ResponseWriter, _ *http.Request) {
			answer(w, `{"jobs":[{"id":1,"runner_name":"other"},{"id":2,"runner_name":"tico-1"}]}`)
		})
		mux.HandleFunc("GET /repos/acme/app/check-runs/2/annotations", func(w http.ResponseWriter, _ *http.Request) { answer(w, c.notes) })
		mux.HandleFunc("GET /repos/acme/app/actions/runs/7", func(w http.ResponseWriter, _ *http.Request) {
			status := "completed"
			if looks++; looks == 1 {
				status = "in_progress"
			}
			answer(w, fmt.Sprintf(`{"id":7,"status":%q,"conclusion":%q,"run_attempt":%d,"workflow_id":3,"head_branch":"b","event":"push"}`,
				status, c.conclusion, c.attempt))
		})
		mux.HandleFunc("GET /repos/acme/app/actions/workflows/3/runs", func(w http.ResponseWriter, _ *http.Request) {
			answer(w, fmt.Sprintf(`{"workflow_runs":[{"id":%d}]}`, c.newest))
		})
		mux.HandleFunc("POST /repos/acme/app/actions/runs/7/rerun-failed-jobs", func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusCreated)
		})
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			asked = append(asked, r.Method)
			if r.Header.Get("Authorization") != "Bearer key" {
				t.Errorf("%s: signed in as %q", name, r.Header.Get("Authorization"))
			}
			mux.ServeHTTP(w, r)
		}))
		reruns := &Reruns{API: server.URL, Auth: func(context.Context) (string, error) { return "key", nil }, Log: slog.New(slog.DiscardHandler)}
		job := &scaleset.JobCompleted{Result: c.result, RunnerName: "tico-1"}
		job.OwnerName, job.RepositoryName, job.WorkflowRunID = "acme", "app", 7
		reruns.Ended(t.Context(), job)
		reruns.Ended(t.Context(), job) // GitHub said it twice
		server.Close()
		if again := slices.Contains(asked, http.MethodPost); again != c.again {
			t.Errorf("%s: started again: %v, after %v", name, again, asked)
		}
	}
}

func TestTheAppsTokenIsKept(t *testing.T) {
	asked := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked++
		if r.URL.Path != "/app/installations/5/access_tokens" || r.Header.Get("Authorization") != "Bearer signed" {
			t.Errorf("asked %s as %q", r.URL.Path, r.Header.Get("Authorization"))
		}
		_, _ = io.WriteString(w, `{"token":"key","expires_at":"2999-01-01T00:00:00Z"}`)
	}))
	defer server.Close()
	token := installationToken(server.URL, 5, scaleset.JWTProviderFunc(func(context.Context) (string, error) { return "signed", nil }))
	for range 2 {
		if got, err := token(t.Context()); got != "key" || err != nil {
			t.Fatalf("got %q, %v", got, err)
		}
	}
	if asked != 1 {
		t.Fatalf("asked %d times", asked)
	}
}
