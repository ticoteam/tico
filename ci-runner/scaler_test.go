package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/actions/scaleset"
)

type fakeCompute struct {
	mu    sync.Mutex
	calls []string
	fail  map[string]error
	place Place
	stays bool // End says the machine is not gone yet
}

func (f *fakeCompute) call(what, name string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, what+" "+name)
	return f.fail[what+" "+name]
}
func (f *fakeCompute) Want(_ context.Context, r Runner) (Place, error) {
	return f.place, f.call("want", r.Name)
}
func (f *fakeCompute) Ready(_ context.Context, r Runner) (string, error) {
	return "held-" + r.Request, f.call("ready", r.Name)
}
func (f *fakeCompute) Renew(_ context.Context, r Runner) error { return f.call("renew", r.Name) }
func (f *fakeCompute) End(_ context.Context, r Runner) (bool, error) {
	return !f.stays, f.call("end", r.Name)
}

type fakeGitHub struct {
	took []int64
	used bool // the name was registered before
	busy bool // the runner has a job
}

func (f *fakeGitHub) AcquireJobs(_ context.Context, ids []int64) ([]int64, error) {
	f.took = append(f.took, ids...)
	return ids, nil
}
func (f *fakeGitHub) Register(_ context.Context, name string) (int64, string, error) {
	if f.used {
		return 0, "", errNameUsed
	}
	return 7, "config-" + name, nil
}
func (f *fakeGitHub) Remove(context.Context, int64) error {
	if f.busy {
		return errHasJob
	}
	return nil
}

func scaler(t *testing.T) (*Scaler, *fakeGitHub, *fakeCompute) {
	github, compute := &fakeGitHub{}, &fakeCompute{fail: map[string]error{}, place: Place{Request: "r1"}}
	return &Scaler{
		Runners: github, Compute: compute, Path: filepath.Join(t.TempDir(), "state.json"), state: newState("tico"),
		Log: slog.New(slog.NewTextHandler(io.Discard, nil)), Now: func() time.Time { return noon },
		Allow: func(context.Context, scaleset.JobMessageBase) error { return nil },
	}, github, compute
}

func (s *Scaler) both(t *testing.T) {
	s.Tick(t.Context(), true)
	s.Tick(t.Context(), false)
}

func (f *fakeCompute) expect(t *testing.T, want ...string) {
	t.Helper()
	slices.Sort(f.calls)
	if !slices.Equal(f.calls, want) {
		t.Fatalf("got %v, want %v", f.calls, want)
	}
	f.calls = nil
}

func TestAJobFromOfferToEnd(t *testing.T) {
	s, github, compute := scaler(t)
	compute.stays = true
	say := func(message *scaleset.RunnerScaleSetMessage) {
		t.Helper()
		if err := s.Scale(t.Context(), github, message); err != nil {
			t.Fatal(err)
		}
		s.both(t)
	}
	say(assigned(1))
	compute.expect(t, "want tico-1-1")
	say(started(1, "tico-1-1"))
	compute.expect(t, "ready tico-1-1")
	if kept := s.state.Runners["tico-1-1"]; kept.Reservation != "held-r1" || kept.Config != "" {
		t.Fatalf("got %+v", kept)
	}
	say(nil)
	compute.expect(t, "renew tico-1-1")
	say(completed(1, "tico-1-1"))
	compute.expect(t, "end tico-1-1")
	compute.stays = false
	say(nil)
	compute.expect(t, "end tico-1-1")
	say(nil)
	compute.expect(t)
	if kept, err := load(s.Path, "tico"); err != nil || len(kept.Runners)+len(kept.Jobs) != 0 {
		t.Fatalf("left behind: %+v, %v", kept, err)
	}
}

func TestAForkIsNeverTakenAndAnUncheckedJobIsOfferedAgain(t *testing.T) {
	s, github, _ := scaler(t)
	s.Allow = func(_ context.Context, job scaleset.JobMessageBase) error {
		return map[int64]error{1: nil, 2: fmt.Errorf("%w: a fork", errRefused), 3: errors.New("GitHub is down")}[job.RunnerRequestID]
	}
	offer := func(ids ...int64) *scaleset.RunnerScaleSetMessage {
		message := &scaleset.RunnerScaleSetMessage{}
		for _, id := range ids {
			message.JobAvailableMessages = append(message.JobAvailableMessages, &scaleset.JobAvailable{JobMessageBase: base(id)})
		}
		return message
	}
	if err := s.Scale(t.Context(), github, offer(1, 2)); err != nil {
		t.Fatalf("a refusal is an answer: %v", err)
	}
	if err := s.Scale(t.Context(), github, offer(1, 3)); err == nil {
		t.Fatal("an unchecked job must be offered again")
	}
	if !slices.Equal(github.took, []int64{1, 1}) {
		t.Fatalf("took %v", github.took)
	}
}

func TestOneRunnersTroubleHoldsUpNoOther(t *testing.T) {
	s, github, compute := scaler(t)
	compute.fail["want tico-1-1"] = errors.New("no")
	if err := s.Scale(t.Context(), github, assigned(1, 2)); err != nil {
		t.Fatal(err)
	}
	s.both(t)
	compute.expect(t, "want tico-1-1", "want tico-2-2")
	s.both(t)
	compute.expect(t, "want tico-1-1", "want tico-2-2")
}

func TestAJobNoPlaceCouldStartGetsAnotherRunnerAMinuteLater(t *testing.T) {
	s, github, compute := scaler(t)
	compute.place = Place{Why: "stopped", Over: true}
	if err := s.Scale(t.Context(), github, assigned(1)); err != nil {
		t.Fatal(err)
	}
	s.both(t)
	s.both(t)
	compute.expect(t, "want tico-1-1")
	s.Now = func() time.Time { return noon.Add(tryAgainAfter) }
	compute.place = Place{Request: "r2"}
	s.both(t) // the first runner ends
	s.both(t) // and another takes its place
	compute.expect(t, "end tico-1-1", "want tico-1-2")
}

func TestARunnerThatJustGotAJobIsNotStopped(t *testing.T) {
	s, github, compute := scaler(t)
	for _, message := range []*scaleset.RunnerScaleSetMessage{assigned(1), completed(1, "")} { // cancelled before it started
		if err := s.Scale(t.Context(), github, message); err != nil {
			t.Fatal(err)
		}
		if len(message.JobAssignedMessages) > 0 {
			s.both(t)
		}
	}
	compute.calls, github.busy = nil, true
	s.Tick(t.Context(), false)
	compute.expect(t)
	if err := s.Scale(t.Context(), github, started(2, "tico-1-1")); err != nil {
		t.Fatal(err)
	}
	s.both(t)
	compute.expect(t, "ready tico-1-1")
}

func TestARunnerWhoseConfigWasLostIsReplaced(t *testing.T) {
	s, github, compute := scaler(t)
	github.used = true
	if err := s.Scale(t.Context(), github, assigned(1)); err != nil {
		t.Fatal(err)
	}
	s.both(t)
	github.used = false
	s.both(t)
	compute.expect(t, "end tico-1-1", "want tico-1-2")
}
