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
	"testing/synctest"
	"time"

	"github.com/actions/scaleset"
)

type fakeCompute struct {
	mu    sync.Mutex
	calls []string
	fail  map[string]error
	place Place
	stays bool          // End says the machine is not gone yet
	stuck chan struct{} // End answers nobody until this closes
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
	err := f.call("end", r.Name)
	if f.stuck != nil {
		<-f.stuck
	}
	return !f.stays, err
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
		Runners: github, Compute: compute, Path: filepath.Join(t.TempDir(), "state.json"), state: numbered(), Most: 100,
		Log: slog.New(slog.NewTextHandler(io.Discard, nil)), Now: func() time.Time { return noon },
	}, github, compute
}

func (s *Scaler) all(t *testing.T) {
	for _, now := range []phase{waiting, holding, reporting, ending} {
		s.Tick(t.Context(), now)
	}
}

func (f *fakeCompute) expect(t *testing.T, want ...string) {
	t.Helper()
	slices.Sort(f.calls)
	if !slices.Equal(f.calls, want) {
		t.Fatalf("got %v, want %v", f.calls, want)
	}
	f.calls = nil
}

func TestAJobFromStartToEnd(t *testing.T) {
	s, github, compute := scaler(t)
	compute.stays = true
	say := func(message *scaleset.RunnerScaleSetMessage) {
		t.Helper()
		if err := s.Scale(t.Context(), github, message); err != nil {
			t.Fatal(err)
		}
		s.all(t)
	}
	say(counts(1, 0))
	compute.expect(t, "want tico-1")
	say(started("tico-1", 1, 1))
	compute.expect(t, "ready tico-1")
	if kept := s.state.Runners["tico-1"]; kept.Reservation != "held-r1" || kept.Config != "" {
		t.Fatalf("got %+v", kept)
	}
	say(nil)
	compute.expect(t, "renew tico-1")
	say(ended("tico-1", 0, 0))
	compute.expect(t, "end tico-1")
	compute.stays = false
	say(nil)
	compute.expect(t, "end tico-1")
	say(nil)
	compute.expect(t)
	if kept, err := load(s.Path, "tico"); err != nil || len(kept.Runners)+kept.Jobs != 0 {
		t.Fatalf("left behind: %+v, %v", kept, err)
	}
}

func TestEveryOfferedJobIsTaken(t *testing.T) {
	s, github, _ := scaler(t)
	offers := &scaleset.RunnerScaleSetMessage{}
	for id := range int64(2) {
		offers.JobAvailableMessages = append(offers.JobAvailableMessages, &scaleset.JobAvailable{JobMessageBase: scaleset.JobMessageBase{RunnerRequestID: id}})
	}
	if err := s.Scale(t.Context(), github, offers); err != nil || !slices.Equal(github.took, []int64{0, 1}) {
		t.Fatalf("took %v, %v", github.took, err)
	}
}

func TestOneRunnersTroubleHoldsUpNoOther(t *testing.T) {
	s, github, compute := scaler(t)
	compute.fail["want tico-1"] = errors.New("no")
	if err := s.Scale(t.Context(), github, counts(2, 0)); err != nil {
		t.Fatal(err)
	}
	s.all(t)
	compute.expect(t, "want tico-1", "want tico-2")
	s.all(t)
	compute.expect(t, "want tico-1", "want tico-2")
}

func TestAJobNoPlaceCouldStartGetsAnotherRunnerAMinuteLater(t *testing.T) {
	s, github, compute := scaler(t)
	compute.place = Place{Why: "stopped", Over: true}
	if err := s.Scale(t.Context(), github, counts(1, 0)); err != nil {
		t.Fatal(err)
	}
	s.all(t)
	s.all(t)
	compute.expect(t, "want tico-1")
	s.Now = func() time.Time { return noon.Add(tryAgainAfter) }
	compute.place = Place{Request: "r2"}
	s.all(t) // the first runner ends
	s.all(t) // and another takes its place
	compute.expect(t, "end tico-1", "want tico-2")
}

func TestARunnerThatJustGotAJobIsNotStopped(t *testing.T) {
	s, github, compute := scaler(t)
	for _, message := range []*scaleset.RunnerScaleSetMessage{counts(1, 0), ended("", 0, 0)} { // cancelled before it started
		if err := s.Scale(t.Context(), github, message); err != nil {
			t.Fatal(err)
		}
		if message.Statistics.TotalAssignedJobs > 0 {
			s.all(t)
		}
	}
	compute.calls, github.busy = nil, true
	s.Tick(t.Context(), ending)
	compute.expect(t)
	s.Tick(t.Context(), reporting) // compute hears of it even when GitHub's word never comes
	compute.expect(t, "ready tico-1")
	s.state.Runners["tico-1"].Ending = true // its job ended while Remove was on its way
	if err := s.end(t.Context(), Runner{Name: "tico-1", GitHubID: 7}); err != nil || !s.state.Runners["tico-1"].Ending {
		t.Fatalf("a finished runner is kept: %v", err)
	}
}

func TestNoRunnerIsStartedForOldCounts(t *testing.T) {
	s, github, compute := scaler(t)
	s.state.Apply(counts(1, 0)) // from before a restart
	s.all(t)
	compute.expect(t)
	if err := s.Scale(t.Context(), github, counts(1, 0)); err != nil {
		t.Fatal(err)
	}
	s.Lost()
	s.all(t)
	compute.expect(t)
}

func TestARunnerWhoseConfigWasLostIsReplaced(t *testing.T) {
	s, github, compute := scaler(t)
	github.used = true
	if err := s.Scale(t.Context(), github, counts(1, 0)); err != nil {
		t.Fatal(err)
	}
	s.all(t)
	github.used = false
	s.all(t)
	compute.expect(t, "end tico-1", "want tico-2")
}

func TestStuckEndsHoldUpNoRenewal(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		s, _, compute := scaler(t)
		compute.stuck = make(chan struct{})
		for n := range atOnce + 1 { // more than there are slots
			name := fmt.Sprintf("ending-%d", n)
			s.state.Runners[name] = &Runner{Name: name, Started: true, Ending: true, Reservation: "held"}
		}
		s.state.Runners["busy"] = &Runner{Name: "busy", Started: true, Reservation: "held"}
		var ends sync.WaitGroup
		ends.Go(func() { s.Tick(t.Context(), ending) })
		synctest.Wait() // every slot has an End that does not answer
		compute.calls = nil
		for range 2 {
			s.Tick(t.Context(), holding)
		}
		compute.expect(t, "renew busy", "renew busy")
		close(compute.stuck)
		ends.Wait()
	})
}
