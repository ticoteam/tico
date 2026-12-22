package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/actions/scaleset"
)

// Compute is the pool. The list order, waiting, spending and the machines themselves are its business, not ours.
type Compute interface {
	// Want asks for a machine for a runner, or asks again how that is going. It is safe to repeat.
	Want(ctx context.Context, runner Runner) error
	// Ready says a runner took a job, so its machine is up and in use.
	Ready(ctx context.Context, name string) error
	// Renew keeps a running machine's place.
	Renew(ctx context.Context, name string) error
	// End gives a machine back, and says whether it is gone.
	End(ctx context.Context, name string) (bool, error)
}

// GitHub is the part of the scale set client that takes jobs.
type GitHub interface {
	AcquireJobs(ctx context.Context, requestIDs []int64) ([]int64, error)
}

// Scaler is one scale set: one machine size of one pool. GitHub's listener calls Scale for each message and Tick keeps
// the machines going in between.
type Scaler struct {
	GitHub  GitHub
	Allow   func(context.Context, scaleset.JobMessageBase) error
	Compute Compute
	Path    string // the state file
	Log     *slog.Logger
	Now     func() time.Time

	mu    sync.Mutex
	state *State
}

// Scale returns an error only when the message must come again: GitHub resends one that was not acknowledged.
func (s *Scaler) Scale(ctx context.Context, message *scaleset.RunnerScaleSetMessage) error {
	if message == nil {
		return nil
	}
	if err := s.take(ctx, message.JobAvailableMessages); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.state.Apply(message, s.Now())
	s.state.Balance()
	return s.state.save(s.Path)
}

// take accepts the offered jobs that may run here. A job we could not check is offered again; the others still go on.
func (s *Scaler) take(ctx context.Context, offers []*scaleset.JobAvailable) error {
	var wanted []int64
	var unsure []error
	for _, offer := range offers {
		err := s.Allow(ctx, offer.JobMessageBase)
		switch {
		case err == nil:
			wanted = append(wanted, offer.RunnerRequestID)
		case errors.Is(err, errRefused):
			s.Log.Warn("job refused", "repo", offer.OwnerName+"/"+offer.RepositoryName, "run", offer.WorkflowRunID, "why", err)
		default:
			unsure = append(unsure, err)
		}
	}
	if len(wanted) > 0 {
		if _, err := s.GitHub.AcquireJobs(ctx, wanted); err != nil {
			unsure = append(unsure, fmt.Errorf("take jobs: %w", err))
		}
	}
	return errors.Join(unsure...)
}

// Tick moves every runner one step. One runner's trouble never holds up another's.
func (s *Scaler) Tick(ctx context.Context) {
	s.mu.Lock()
	runners := make([]Runner, 0, len(s.state.Runners))
	for _, runner := range s.state.Runners {
		runners = append(runners, *runner)
	}
	s.mu.Unlock()

	var work sync.WaitGroup
	for _, runner := range runners {
		work.Go(func() {
			if err := s.step(ctx, runner); err != nil && ctx.Err() == nil {
				s.Log.Warn("runner step failed; it is tried again", "runner", runner.Name, "why", err)
			}
		})
	}
	work.Wait()
}

func (s *Scaler) step(ctx context.Context, runner Runner) error {
	switch {
	case runner.Ending:
		gone, err := s.Compute.End(ctx, runner.Name)
		if err != nil || !gone {
			return err
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		delete(s.state.Runners, runner.Name)
		return s.state.save(s.Path)
	case !runner.Started:
		return s.Compute.Want(ctx, runner)
	case !runner.Ready:
		if err := s.Compute.Ready(ctx, runner.Name); err != nil {
			return err
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		if kept := s.state.Runners[runner.Name]; kept != nil {
			kept.Ready = true
		}
		return s.state.save(s.Path)
	default:
		return s.Compute.Renew(ctx, runner.Name)
	}
}
