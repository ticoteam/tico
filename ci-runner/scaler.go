package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"time"

	"github.com/actions/scaleset"
)

// Compute is the pool. The list order, waiting, spending and the machines themselves are its business, not ours.
type Compute interface {
	// Want asks for a machine for a runner, or asks again how that is going. It is safe to repeat.
	Want(ctx context.Context, runner Runner) (Place, error)
	// Ready says a runner took a job, so its machine is up and in use. It gives the reservation to hold and give back.
	Ready(ctx context.Context, runner Runner) (reservation string, err error)
	// Renew keeps a running machine's place.
	Renew(ctx context.Context, runner Runner) error
	// End gives a machine back, and says whether it is gone.
	End(ctx context.Context, runner Runner) (gone bool, err error)
}

// Place is how a runner's request for a machine is going.
type Place struct {
	Request string // the machine being started, if one is
	Why     string // what it waits for
	Over    bool   // no machine will come for this runner: every place in the list was tried
}

// Runners registers runners with GitHub.
type Runners interface {
	// Register gives the runner's one-use config, or errNameUsed.
	Register(ctx context.Context, name string) (id int64, config string, err error)
	// Remove keeps a runner from taking a job, or says errHasJob because it has one.
	Remove(ctx context.Context, id int64) error
}

var (
	errNameUsed = errors.New("this runner name was already registered")
	errHasJob   = errors.New("this runner has a job")
)

// Taker takes the jobs that GitHub offers. github.com assigns jobs without an offer; a GitHub server can still make one.
type Taker interface {
	AcquireJobs(ctx context.Context, requestIDs []int64) ([]int64, error)
}

// Scaler is one scale set: one machine size of one pool. GitHub's listener calls Scale for each message and Tick keeps
// the machines going in between.
type Scaler struct {
	Runners Runners
	Compute Compute
	Path    string // the state file
	Most    int    // runners at once
	Log     *slog.Logger
	Now     func() time.Time
	Ended   func(context.Context, *scaleset.JobCompleted) // hears of every job that ended; may be nil

	mu    sync.Mutex
	state *State
	heard bool // GitHub's counts are from the session that is open now
}

// tryAgainAfter is how long a job waits for a new runner after no place in the list could start one.
const tryAgainAfter = time.Minute

// atOnce limits how many runners of one phase take a step at the same time. One push can ask for dozens of machines,
// and each start takes the service a few seconds.
const atOnce = 16

// renewFor is how long one renewal may take. A stuck one is dropped, and the next round asks again.
const renewFor = 15 * time.Second

// A phase has its own rounds and its own slots, so a slow one never delays another.
type phase int

const (
	waiting   phase = iota // for a machine, or for a job
	reporting              // has a job that compute has not heard of
	holding                // has a job, and compute knows: its place is renewed
	ending
)

func (r *Runner) phase() phase {
	switch {
	case r.Ending:
		return ending
	case !r.Started:
		return waiting
	case r.Reservation == "":
		return reporting
	default:
		return holding
	}
}

// Scale returns an error only when the message must come again: GitHub resends one that was not acknowledged.
func (s *Scaler) Scale(ctx context.Context, from Taker, message *scaleset.RunnerScaleSetMessage) error {
	if message == nil {
		return nil
	}
	s.tell(message)
	if s.Ended != nil {
		for _, job := range message.JobCompletedMessages {
			go s.Ended(context.WithoutCancel(ctx), job)
		}
	}
	if offers := message.JobAvailableMessages; len(offers) > 0 {
		var wanted []int64
		for _, offer := range offers {
			wanted = append(wanted, offer.RunnerRequestID)
		}
		if _, err := from.AcquireJobs(ctx, wanted); err != nil {
			return fmt.Errorf("take jobs: %w", err)
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.state.Apply(message)
	s.state.Balance(s.Now(), s.Most)
	s.heard = true
	return s.state.save(s.Path)
}

// Lost says GitHub's messages stopped. The runners there are go on, and none are started for counts that may be old.
func (s *Scaler) Lost() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.heard = false
}

// tell logs what GitHub said, so a job can be followed from here to its run.
func (s *Scaler) tell(message *scaleset.RunnerScaleSetMessage) {
	log := func(what string, job scaleset.JobMessageBase, more ...any) {
		s.Log.Info(what, append([]any{"repo", job.OwnerName + "/" + job.RepositoryName, "run", job.WorkflowRunID,
			"job", job.JobID, "event", job.EventName}, more...)...)
	}
	for _, one := range message.JobAvailableMessages {
		log("job offered", one.JobMessageBase)
	}
	for _, one := range message.JobAssignedMessages {
		log("job assigned", one.JobMessageBase)
	}
	for _, one := range message.JobStartedMessages {
		log("job started", one.JobMessageBase, "runner", one.RunnerName)
	}
	for _, one := range message.JobCompletedMessages {
		log("job ended", one.JobMessageBase, "runner", one.RunnerName, "result", one.Result)
	}
	if now := message.Statistics; now != nil {
		s.Log.Info("counts", "jobs", now.TotalAssignedJobs, "running", now.TotalRunningJobs)
	}
}

// Tick moves the runners in one phase one step. One runner's trouble never holds up another's.
func (s *Scaler) Tick(ctx context.Context, now phase) {
	s.mu.Lock()
	if now == waiting && !s.heard {
		s.mu.Unlock()
		return
	}
	if now == waiting && len(s.state.Balance(s.Now(), s.Most)) > 0 {
		if err := s.state.save(s.Path); err != nil {
			s.Log.Warn("could not save", "why", err)
		}
	}
	var runners []Runner
	for _, runner := range s.state.Runners {
		if runner.phase() == now {
			runners = append(runners, *runner)
		}
	}
	s.mu.Unlock()
	slices.SortFunc(runners, func(a, b Runner) int { return a.QueuedAt.Compare(b.QueuedAt) })

	var work sync.WaitGroup
	slots := make(chan struct{}, atOnce)
	for _, runner := range runners {
		slots <- struct{}{}
		work.Go(func() {
			defer func() { <-slots }()
			if err := s.step(ctx, runner); err != nil && ctx.Err() == nil {
				s.Log.Warn("runner step failed; it is tried again", "runner", runner.Name, "why", err)
			}
		})
	}
	work.Wait()
}

// change edits one runner and saves. A runner that is gone by now stays gone.
func (s *Scaler) change(name string, edit func(*Runner)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if kept := s.state.Runners[name]; kept != nil {
		edit(kept)
	}
	return s.state.save(s.Path)
}

func (s *Scaler) step(ctx context.Context, runner Runner) error {
	switch runner.phase() {
	case ending:
		return s.end(ctx, runner)
	case waiting:
		return s.start(ctx, runner)
	case reporting:
		if runner.Request == "" { // the answer that named its machine was lost
			place, err := s.Compute.Want(ctx, runner)
			if err != nil {
				return err
			}
			runner.Request = place.Request
		}
		reservation, err := s.Compute.Ready(ctx, runner)
		if err != nil {
			return err
		}
		return s.change(runner.Name, func(kept *Runner) {
			kept.Request, kept.Reservation, kept.Config = runner.Request, reservation, ""
		})
	default:
		ctx, done := context.WithTimeout(ctx, renewFor)
		defer done()
		return s.Compute.Renew(ctx, runner)
	}
}

func (s *Scaler) start(ctx context.Context, runner Runner) error {
	if !runner.OverAt.IsZero() {
		if s.Now().Sub(runner.OverAt) < tryAgainAfter {
			return nil
		}
		return s.change(runner.Name, func(kept *Runner) { kept.Ending = !kept.Started })
	}
	if runner.Config == "" {
		id, config, err := s.Runners.Register(ctx, runner.Name)
		if errors.Is(err, errNameUsed) { // registered just before a crash, and its config is lost
			return s.change(runner.Name, func(kept *Runner) { kept.Ending = true })
		}
		if err != nil {
			return fmt.Errorf("register: %w", err)
		}
		runner.GitHubID, runner.Config = id, config
		if err := s.change(runner.Name, func(kept *Runner) { kept.GitHubID, kept.Config = id, config }); err != nil {
			return err
		}
	}
	place, err := s.Compute.Want(ctx, runner)
	if err != nil {
		return err
	}
	if place.Over {
		s.Log.Warn("no machine for this runner; another is made in a minute", "runner", runner.Name, "why", place.Why)
		return s.change(runner.Name, func(kept *Runner) {
			if !kept.Started {
				kept.OverAt = s.Now()
			}
		})
	}
	if place.Request == "" || place.Request == runner.Request {
		return nil
	}
	s.Log.Info("machine starting", "runner", runner.Name, "request", place.Request)
	return s.change(runner.Name, func(kept *Runner) {
		if kept.Reservation == "" {
			kept.Request = place.Request
		}
	})
}

func (s *Scaler) end(ctx context.Context, runner Runner) error {
	if runner.GitHubID != 0 { // GitHub has the last word on whether a job still runs there
		err := s.Runners.Remove(ctx, runner.GitHubID)
		if errors.Is(err, errHasJob) { // GitHub gave it one just now, and by now may have said so, or that it ended
			return s.change(runner.Name, func(kept *Runner) {
				if !kept.Started {
					kept.Started, kept.Ending, kept.OverAt = true, false, time.Time{}
				}
			})
		}
		if err != nil {
			return fmt.Errorf("remove from GitHub: %w", err)
		}
	}
	gone, err := s.Compute.End(ctx, runner)
	if err != nil || !gone {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.state.Runners, runner.Name)
	return s.state.save(s.Path)
}
