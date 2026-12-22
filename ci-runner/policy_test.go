package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/actions/scaleset"
)

func TestOnlyTheRepositorysOwnCodeRunsOnOurMachines(t *testing.T) {
	for name, c := range map[string]struct {
		status  int
		body    string
		refused bool
		retry   bool
	}{
		"own branch":   {status: 200, body: `{"repository":{"full_name":"acme/app"},"head_repository":{"full_name":"Acme/App"}}`},
		"fork":         {status: 200, body: `{"repository":{"full_name":"acme/app"},"head_repository":{"full_name":"eve/app"}}`, refused: true},
		"deleted fork": {status: 200, body: `{"repository":{"full_name":"acme/app"},"head_repository":null}`, refused: true},
		"empty":        {status: 200, body: `{}`, refused: true},
		"not ours":     {status: 404, refused: true},
		"GitHub down":  {status: 502, retry: true},
		"not JSON":     {status: 200, body: `<html>`, retry: true},
	} {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/repos/acme/app/actions/runs/7" || r.Header.Get("Authorization") != "Bearer token" {
					t.Errorf("asked for %s", r.URL.Path)
				}
				w.WriteHeader(c.status)
				_, _ = io.WriteString(w, c.body)
			}))
			defer server.Close()
			runs := &Runs{API: server.URL, HTTP: server.Client(), Token: func(context.Context) (string, error) { return "token", nil }}
			job := scaleset.JobMessageBase{OwnerName: "acme", RepositoryName: "app", WorkflowRunID: 7}
			err := runs.Allow(t.Context(), job)
			if (err != nil) != (c.refused || c.retry) || errors.Is(err, errRefused) != c.refused {
				t.Fatalf("got %v", err)
			}
		})
	}
}

func TestAJobThatNamesNoRunIsRefused(t *testing.T) {
	if err := (&Runs{}).Allow(t.Context(), scaleset.JobMessageBase{}); !errors.Is(err, errRefused) {
		t.Fatalf("got %v", err)
	}
}
