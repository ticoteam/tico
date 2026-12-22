package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"

	"github.com/actions/scaleset"
)

// errRefused is an answer, not a failure: the job never runs on our machines. Any other error means we could not tell.
var errRefused = errors.New("refused")

// Runs answers questions about a workflow run from GitHub's REST API.
type Runs struct {
	API   string // https://api.github.com
	Token func(context.Context) (string, error)
	HTTP  *http.Client
}

type repository struct {
	FullName string `json:"full_name"`
}

type workflowRun struct {
	Repository     repository  `json:"repository"`
	HeadRepository *repository `json:"head_repository"`
}

// Allow says whether a job may run on our machines. Code from a fork never does. This is checked here, before a machine
// is asked for, because a fork can change the runs-on line in its own pull request.
func (r *Runs) Allow(ctx context.Context, job scaleset.JobMessageBase) error {
	if job.OwnerName == "" || job.RepositoryName == "" || job.WorkflowRunID == 0 {
		return fmt.Errorf("%w: the job does not name its repository and run", errRefused)
	}
	where := fmt.Sprintf("%s/repos/%s/%s/actions/runs/%d",
		r.API, url.PathEscape(job.OwnerName), url.PathEscape(job.RepositoryName), job.WorkflowRunID)
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, where, nil)
	if err != nil {
		return err
	}
	token, err := r.Token(ctx)
	if err != nil {
		return fmt.Errorf("get a GitHub token: %w", err)
	}
	request.Header.Set("Authorization", "Bearer "+token)
	request.Header.Set("Accept", "application/vnd.github+json")
	response, err := r.HTTP.Do(request)
	if err != nil {
		return fmt.Errorf("read the workflow run: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode == http.StatusNotFound {
		return fmt.Errorf("%w: GitHub does not show us this run", errRefused)
	}
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("read the workflow run: GitHub answered %d", response.StatusCode)
	}
	var run workflowRun
	if err := json.NewDecoder(response.Body).Decode(&run); err != nil {
		return fmt.Errorf("read the workflow run: %w", err)
	}
	return run.allowed()
}

func (run workflowRun) allowed() error {
	// GitHub sends no head repository once a fork is deleted.
	if run.Repository.FullName == "" || run.HeadRepository == nil || run.HeadRepository.FullName == "" {
		return fmt.Errorf("%w: the run does not say where its code comes from", errRefused)
	}
	if !strings.EqualFold(run.HeadRepository.FullName, run.Repository.FullName) {
		return fmt.Errorf("%w: the code comes from a fork", errRefused)
	}
	return nil
}
