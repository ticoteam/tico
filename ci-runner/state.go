package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"time"

	"github.com/actions/scaleset"
)

// Job is one GitHub job we took that has not finished.
type Job struct {
	ID       int64     `json:"id"` // GitHub's runner request ID
	Repo     string    `json:"repo"`
	QueuedAt time.Time `json:"queuedAt"`
	Runner   string    `json:"runner,omitempty"` // the runner GitHub gave it, once it starts
}

// Runner is one throwaway machine. GitHub gives a waiting job to any free runner of the set, so a runner made for one
// job may run another. That is why the two are counted against each other and never paired up in advance.
type Runner struct {
	Name     string    `json:"name"` // never used twice; also the work ID it holds compute under
	QueuedAt time.Time `json:"queuedAt"`
	Started  bool      `json:"started"`
	Ending   bool      `json:"ending"` // to be stopped, and forgotten once compute says so

	GitHubID    int64     `json:"githubID,omitempty"`
	Config      string    `json:"config,omitempty"`      // its one-use GitHub config, a secret; dropped once its job starts
	Request     string    `json:"request,omitempty"`     // the machine that is starting for it
	Reservation string    `json:"reservation,omitempty"` // held once compute knows its job started
	OverAt      time.Time `json:"overAt,omitzero"`       // when compute said no machine will come
}

// State is what one scale set knows. It is saved before a message is acknowledged, so a restart repeats a message and
// never loses one. Every change here is safe to apply twice.
type State struct {
	Jobs    map[int64]*Job     `json:"jobs"`
	Runners map[string]*Runner `json:"runners"`
	// Done keeps finished jobs for a day, so a repeated message cannot bring one back.
	Done map[int64]time.Time `json:"done"`
	Made int                 `json:"made"` // runners made so far

	set string // starts each runner's name, so two sets never share one
}

const doneFor = 24 * time.Hour

func newState(set string) *State {
	return &State{set: set, Jobs: map[int64]*Job{}, Runners: map[string]*Runner{}, Done: map[int64]time.Time{}}
}

// Apply takes in what GitHub said. JobAvailable is not here: those are offers, and taking one makes it JobAssigned.
func (s *State) Apply(message *scaleset.RunnerScaleSetMessage, now time.Time) {
	for id, at := range s.Done {
		if now.Sub(at) > doneFor {
			delete(s.Done, id)
		}
	}
	for _, one := range message.JobAssignedMessages {
		s.job(one.JobMessageBase)
	}
	for _, one := range message.JobStartedMessages {
		if job := s.job(one.JobMessageBase); job != nil {
			job.Runner = one.RunnerName
		}
		if runner := s.Runners[one.RunnerName]; runner != nil {
			runner.Started = true
		}
	}
	for _, one := range message.JobCompletedMessages {
		// A job cancelled before it started names no runner. Balance then ends one that is not needed.
		if runner := s.Runners[one.RunnerName]; runner != nil {
			runner.Ending = true
		}
		delete(s.Jobs, one.RunnerRequestID)
		s.Done[one.RunnerRequestID] = now
	}
}

func (s *State) job(from scaleset.JobMessageBase) *Job {
	if _, done := s.Done[from.RunnerRequestID]; done {
		return nil
	}
	if job := s.Jobs[from.RunnerRequestID]; job != nil {
		return job
	}
	job := &Job{ID: from.RunnerRequestID, Repo: from.OwnerName + "/" + from.RepositoryName, QueuedAt: from.QueueTime}
	s.Jobs[job.ID] = job
	return job
}

// Balance keeps one unstarted runner for each job still waiting. It adds and returns the runners to make, and marks the
// ones nobody needs as ending, newest first.
func (s *State) Balance() []*Runner {
	var waiting []*Job
	for _, job := range s.Jobs {
		if job.Runner == "" {
			waiting = append(waiting, job)
		}
	}
	slices.SortFunc(waiting, func(a, b *Job) int {
		return cmp.Or(a.QueuedAt.Compare(b.QueuedAt), cmp.Compare(a.ID, b.ID))
	})
	var spare []*Runner
	for _, runner := range s.Runners {
		if !runner.Started && !runner.Ending {
			spare = append(spare, runner)
		}
	}
	slices.SortFunc(spare, func(a, b *Runner) int {
		return cmp.Or(b.QueuedAt.Compare(a.QueuedAt), cmp.Compare(b.Name, a.Name))
	})
	for len(spare) > len(waiting) {
		spare[0].Ending = true
		spare = spare[1:]
	}
	var added []*Runner
	for _, job := range waiting[len(spare):] {
		s.Made++
		runner := &Runner{Name: fmt.Sprintf("%s-%d-%d", s.set, job.ID, s.Made), QueuedAt: job.QueuedAt}
		s.Runners[runner.Name] = runner
		added = append(added, runner)
	}
	return added
}

// load reads the state file. A missing file is a first start; a damaged one is an error, not an empty state.
func load(path, set string) (*State, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return newState(set), nil
	}
	if err != nil {
		return nil, err
	}
	state := newState(set)
	if err := json.Unmarshal(data, state); err != nil {
		return nil, err
	}
	return state, nil
}

// save replaces the file in one step, so a crash leaves the old state or the new one.
func (s *State) save(path string) error {
	data, err := json.Marshal(s)
	if err != nil {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(path), ".state-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name()) // nothing is left to remove once it is renamed
	_, wrote := file.Write(data)
	synced, closed := file.Sync(), file.Close()
	if err := errors.Join(wrote, synced, closed); err != nil {
		return err
	}
	return os.Rename(file.Name(), path)
}
