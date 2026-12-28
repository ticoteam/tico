package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/actions/scaleset"
)

// Reruns starts a run's failed jobs again when a machine went away under one of them, as Spot machines do. A job that
// failed by itself does not cause that, but when both kinds failed in one run, both are started again.
// Only runs of pull requests from the repository itself count: a deploy is not safe to repeat, and a fork's job ends by
// killing its own runner, which looks the same. The GitHub app needs two more permissions: actions (write), checks (read).
//
// What it waits for is only in memory: a run that ends while the listener restarts is not started again.
type Reruns struct {
	API  string
	Auth func(context.Context) (string, error)
	Log  *slog.Logger
	Wait time.Duration // between looks at a run that still goes on

	mu   sync.Mutex
	seen map[string]time.Time // runner names, and when: each has one job, and GitHub can say twice that it ended
	runs sync.Map             // runs that are waited for
}

// lost is what GitHub writes on a job whose machine was stopped or stopped answering. The last two were seen
// when AWS took a machine back: with its notice (see onReclaim), and without it, when every process is told to stop at
// once. A job that a person cancels says the same as the first of them, but its run ends as cancelled.
var lost = []string{
	"The runner has received a shutdown signal",
	"lost communication with the server",
	"The operation was canceled.",
	"Process completed with exit code 143.",
}

// timedOut is what GitHub writes on a job that ran past its timeout-minutes. It stops the job as a person would, so the
// job also says one of the lines above, but its machine was there all along.
const timedOut = "exceeded the maximum execution time"

const (
	mostAttempts = 3
	longestRun   = 6 * time.Hour
)

// Ended looks into a job that did not succeed, and starts its run's failed jobs again if its machine was lost.
func (r *Reruns) Ended(ctx context.Context, job *scaleset.JobCompleted) {
	if job.EventName != "pull_request" || job.RunnerName == "" || slices.Contains([]string{"succeeded", "canceled", "skipped"}, job.Result) {
		return
	}
	if !r.first(job.RunnerName) {
		return
	}
	repo := "/repos/" + job.OwnerName + "/" + job.RepositoryName
	log := r.Log.With("repo", job.OwnerName+"/"+job.RepositoryName, "run", job.WorkflowRunID, "runner", job.RunnerName)
	attempt, err := r.machineLost(ctx, repo, job.WorkflowRunID, job.RunnerName)
	if err != nil {
		log.Warn("could not see why a job failed", "why", err)
	}
	if attempt == 0 {
		return
	}
	run := fmt.Sprintf("%s/actions/runs/%d", repo, job.WorkflowRunID)
	if _, waits := r.runs.LoadOrStore(run, true); waits {
		return
	}
	defer r.runs.Delete(run)
	why, err := r.again(ctx, repo, run, attempt)
	if err != nil {
		log.Warn("a machine was lost, and its run could not be started again", "why", err)
	} else {
		log.Info("a machine was lost", "then", why)
	}
}

// first says whether this runner's end is news. It forgets the ends that are older than longestRun, so a listener that
// runs for months does not keep them all. An end told again after that still starts nothing twice, because the run's
// attempt is compared before it is started.
func (r *Reruns) first(runner string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := time.Now()
	maps.DeleteFunc(r.seen, func(_ string, at time.Time) bool { return now.Sub(at) > longestRun })
	if _, again := r.seen[runner]; again {
		return false
	}
	if r.seen == nil {
		r.seen = map[string]time.Time{}
	}
	r.seen[runner] = now
	return true
}

// machineLost gives the run's attempt that lost this machine, or 0 when the job failed by itself or ran out of time.
func (r *Reruns) machineLost(ctx context.Context, repo string, run int64, runner string) (int, error) {
	for page := 1; page <= 10; page++ {
		var got struct {
			Jobs []struct {
				ID      int64  `json:"id"`
				Runner  string `json:"runner_name"`
				Attempt int    `json:"run_attempt"`
			} `json:"jobs"`
		}
		if err := r.call(ctx, http.MethodGet, fmt.Sprintf("%s/actions/runs/%d/jobs?per_page=100&page=%d", repo, run, page), &got); err != nil {
			return 0, err
		}
		for _, job := range got.Jobs {
			if job.Runner != runner {
				continue
			}
			var notes []struct {
				Message string `json:"message"`
			}
			if err := r.call(ctx, http.MethodGet, fmt.Sprintf("%s/check-runs/%d/annotations?per_page=100", repo, job.ID), &notes); err != nil {
				return 0, err
			}
			attempt := 0
			for _, note := range notes {
				if strings.Contains(note.Message, timedOut) {
					return 0, nil
				}
				if slices.ContainsFunc(lost, func(words string) bool { return strings.Contains(note.Message, words) }) {
					attempt = job.Attempt
				}
			}
			return attempt, nil
		}
		if len(got.Jobs) < 100 {
			break
		}
	}
	return 0, fmt.Errorf("the run has no job of this runner")
}

// again waits until the whole run has ended, because GitHub starts nothing again before that.
func (r *Reruns) again(ctx context.Context, repo, path string, attempt int) (string, error) {
	ctx, done := context.WithTimeout(ctx, longestRun)
	defer done()
	type repository struct {
		Name string `json:"full_name"`
	}
	type run struct {
		ID         int64      `json:"id"`
		Status     string     `json:"status"`
		Conclusion string     `json:"conclusion"`
		Attempt    int        `json:"run_attempt"`
		Workflow   int64      `json:"workflow_id"`
		Branch     string     `json:"head_branch"`
		Event      string     `json:"event"`
		From       repository `json:"head_repository"`
		In         repository `json:"repository"`
	}
	var now run
	for {
		if err := r.call(ctx, http.MethodGet, path, &now); err != nil {
			return "", err
		}
		if now.From.Name != now.In.Name {
			return "the run is a fork's", nil
		}
		if now.Attempt != attempt {
			return "the run was already started again", nil
		}
		if now.Status == "completed" {
			break
		}
		if sleep(ctx, r.Wait); ctx.Err() != nil {
			return "", ctx.Err()
		}
	}
	if now.Conclusion != "failure" {
		return "the run ended as " + now.Conclusion, nil
	}
	if now.Attempt >= mostAttempts {
		return "the run was tried often enough", nil
	}
	// Starting an old run again could cancel the newer one of the same branch.
	var newest struct {
		Runs []run `json:"workflow_runs"`
	}
	query := url.Values{"branch": {now.Branch}, "event": {now.Event}, "per_page": {"1"}}
	if err := r.call(ctx, http.MethodGet, fmt.Sprintf("%s/actions/workflows/%d/runs?%s", repo, now.Workflow, query.Encode()), &newest); err != nil {
		return "", err
	}
	if len(newest.Runs) > 0 && newest.Runs[0].ID != now.ID {
		return "a newer run took its place", nil
	}
	if err := r.call(ctx, http.MethodPost, path+"/rerun-failed-jobs", nil); err != nil {
		return "", err
	}
	return "its failed jobs were started again", nil
}

// call asks GitHub. A question that got no proper answer is asked twice more, but nothing is started twice.
func (r *Reruns) call(ctx context.Context, method, path string, answer any) error {
	for try := 1; ; try++ {
		token, err := r.Auth(ctx)
		if err != nil {
			err = fmt.Errorf("sign in: %w", err)
		} else {
			err = ask(ctx, method, r.API+path, token, answer)
		}
		if err == nil || errors.Is(err, errRefused) || method != http.MethodGet || try == 3 {
			return err
		}
		if sleep(ctx, r.Wait); ctx.Err() != nil {
			return ctx.Err()
		}
	}
}

// errRefused is GitHub's no, such as a missing permission. Asking again gets the same answer.
var errRefused = errors.New("refused")

// ask makes one request to GitHub's API. The answer is read only into something that is not nil.
func ask(ctx context.Context, method, address, token string, answer any) error {
	ctx, done := context.WithTimeout(ctx, 30*time.Second)
	defer done()
	request, err := http.NewRequestWithContext(ctx, method, address, http.NoBody)
	if err != nil {
		return err
	}
	request.Header.Set("Authorization", "Bearer "+token)
	request.Header.Set("Accept", "application/vnd.github+json")
	request.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	response, err := gitHub.Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 8<<20))
	if err != nil {
		return err
	}
	if response.StatusCode >= 300 {
		var no struct {
			Message string `json:"message"`
		}
		_ = json.Unmarshal(data, &no)
		if response.StatusCode < 500 {
			return fmt.Errorf("GitHub answered %d (%w): %s", response.StatusCode, errRefused, no.Message)
		}
		return fmt.Errorf("GitHub answered %d: %s", response.StatusCode, no.Message)
	}
	if answer == nil {
		return nil
	}
	return json.Unmarshal(data, answer)
}

// installationToken gives the app's token for its organization, and a new one shortly before the old one ends.
func installationToken(api string, installation int64, app scaleset.JWTProvider) func(context.Context) (string, error) {
	var mu sync.Mutex
	var kept struct {
		Token string    `json:"token"`
		Until time.Time `json:"expires_at"`
	}
	return func(ctx context.Context) (string, error) {
		mu.Lock()
		defer mu.Unlock()
		if time.Until(kept.Until) > 5*time.Minute {
			return kept.Token, nil
		}
		signed, err := app.Token(ctx)
		if err != nil {
			return "", err
		}
		err = ask(ctx, http.MethodPost, fmt.Sprintf("%s/app/installations/%d/access_tokens", api, installation), signed, &kept)
		return kept.Token, err
	}
}
