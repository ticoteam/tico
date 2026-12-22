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
	gone  bool
}

func (f *fakeCompute) call(what, name string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, what+" "+name)
	return f.fail[what+" "+name]
}
func (f *fakeCompute) Want(_ context.Context, r Runner) error       { return f.call("want", r.Name) }
func (f *fakeCompute) Ready(_ context.Context, name string) error   { return f.call("ready", name) }
func (f *fakeCompute) Renew(_ context.Context, name string) error   { return f.call("renew", name) }
func (f *fakeCompute) End(_ context.Context, name string) (bool, error) {
	return f.gone, f.call("end", name)
}

type fakeGitHub struct{ took []int64 }

func (f *fakeGitHub) AcquireJobs(_ context.Context, ids []int64) ([]int64, error) {
	f.took = append(f.took, ids...)
	return ids, nil
}

func scaler(t *testing.T) (*Scaler, *fakeGitHub, *fakeCompute) {
	github, compute := &fakeGitHub{}, &fakeCompute{fail: map[string]error{}}
	return &Scaler{
		GitHub: github, Compute: compute, Path: filepath.Join(t.TempDir(), "state.json"), state: newState(),
		Log: slog.New(slog.NewTextHandler(io.Discard, nil)), Now: func() time.Time { return noon },
		Allow: func(context.Context, scaleset.JobMessageBase) error { return nil },
	}, github, compute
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
	s, _, compute := scaler(t)
	say := func(message *scaleset.RunnerScaleSetMessage) {
		t.Helper()
		if err := s.Scale(t.Context(), message); err != nil {
			t.Fatal(err)
		}
		s.Tick(t.Context())
	}
	say(assigned(1))
	compute.expect(t, "want tico-1-1")
	say(started(1, "tico-1-1"))
	compute.expect(t, "ready tico-1-1")
	say(nil)
	compute.expect(t, "renew tico-1-1")
	say(completed(1, "tico-1-1"))
	compute.expect(t, "end tico-1-1")
	compute.gone = true
	say(nil)
	compute.expect(t, "end tico-1-1")
	say(nil)
	compute.expect(t)
	if kept, err := load(s.Path); err != nil || len(kept.Runners)+len(kept.Jobs) != 0 {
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
	if err := s.Scale(t.Context(), offer(1, 2)); err != nil {
		t.Fatalf("a refusal is an answer: %v", err)
	}
	if err := s.Scale(t.Context(), offer(1, 3)); err == nil {
		t.Fatal("an unchecked job must be offered again")
	}
	if !slices.Equal(github.took, []int64{1, 1}) {
		t.Fatalf("took %v", github.took)
	}
}

func TestOneRunnersTroubleHoldsUpNoOther(t *testing.T) {
	s, _, compute := scaler(t)
	compute.fail["want tico-1-1"] = errors.New("no")
	if err := s.Scale(t.Context(), assigned(1, 2)); err != nil {
		t.Fatal(err)
	}
	s.Tick(t.Context())
	compute.expect(t, "want tico-1-1", "want tico-2-2")
	s.Tick(t.Context())
	compute.expect(t, "want tico-1-1", "want tico-2-2")
}
