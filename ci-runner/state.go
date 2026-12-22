package main

import (
	"cmp"
	"crypto/rand"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/actions/scaleset"
)

// Runner is one throwaway machine. GitHub gives a waiting job to any free runner of the set, so a runner is never made
// for one job in particular: there are only as many free runners as jobs that wait.
type Runner struct {
	Name     string    `json:"name"` // never used twice; also the work ID it holds compute under
	QueuedAt time.Time `json:"queuedAt"`
	Started  bool      `json:"started"` // it has a job
	Ending   bool      `json:"ending"`  // to be stopped, and forgotten once compute says so

	GitHubID    int64     `json:"githubID,omitempty"`
	Config      string    `json:"config,omitempty"`      // its one-use GitHub config, a secret; dropped once its job starts
	Request     string    `json:"request,omitempty"`     // the machine that is starting for it
	Reservation string    `json:"reservation,omitempty"` // held once compute knows its job started
	OverAt      time.Time `json:"overAt,omitzero"`       // when compute said no machine will come
}

// State is what one scale set knows. It is saved before a message is acknowledged, so a restart repeats a message and
// never loses one. Every change here is safe to apply twice.
type State struct {
	// GitHub's own counts, from its last message. Its messages about single jobs cannot be counted instead: GitHub takes
	// a job back and assigns it again when no runner is ready in time.
	Jobs    int                `json:"jobs"`    // jobs of this set that have not ended, the running ones too
	Running int                `json:"running"` // those that run
	Runners map[string]*Runner `json:"runners"`

	name func() string
}

func newState(set string) *State {
	return &State{Runners: map[string]*Runner{}, name: func() string { return set + "-" + strings.ToLower(rand.Text()[:12]) }}
}

// Apply takes in what GitHub said.
func (s *State) Apply(message *scaleset.RunnerScaleSetMessage) {
	for _, one := range message.JobStartedMessages {
		if runner := s.Runners[one.RunnerName]; runner != nil && !runner.Started {
			runner.Started, runner.Ending = true, false // one about to be stopped as spare is needed after all
		}
	}
	for _, one := range message.JobCompletedMessages {
		// A job cancelled before it started names no runner. Balance then ends one that is not needed.
		if runner := s.Runners[one.RunnerName]; runner != nil {
			runner.Ending = true
		}
	}
	if now := message.Statistics; now != nil {
		s.Jobs, s.Running = now.TotalAssignedJobs, now.TotalRunningJobs
		for _, runner := range s.Runners { // the word that a job ended can be lost
			runner.Ending = runner.Ending || s.Running == 0 && runner.Reservation != ""
		}
	}
}

// Balance keeps one free runner for each job that waits, and at most `most` runners in all. It adds and returns the
// runners to make, and marks the ones nobody needs as ending, newest first.
func (s *State) Balance(now time.Time, most int) []*Runner {
	var free []*Runner
	for _, runner := range s.Runners {
		if !runner.Ending && !runner.Started {
			free = append(free, runner)
		}
	}
	slices.SortFunc(free, func(a, b *Runner) int {
		return cmp.Or(b.QueuedAt.Compare(a.QueuedAt), cmp.Compare(b.Name, a.Name))
	})
	waiting := max(0, s.Jobs-s.Running)
	for len(free) > waiting {
		free[0].Ending = true
		free = free[1:]
	}
	var added []*Runner
	for range min(waiting-len(free), most-len(s.Runners)) {
		runner := &Runner{Name: s.name(), QueuedAt: now}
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
