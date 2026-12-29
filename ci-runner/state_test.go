package main

import (
	"fmt"
	"math/rand/v2"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"github.com/actions/scaleset"
)

var noon = time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)

// numbered names runners tico-1, tico-2 and so on.
func numbered() *State {
	s, made := newState("tico"), 0
	s.name = func() string { made++; return fmt.Sprintf("tico-%d", made) }
	return s
}

func counts(jobs, running int) *scaleset.RunnerScaleSetMessage {
	return &scaleset.RunnerScaleSetMessage{Statistics: &scaleset.RunnerScaleSetStatistic{TotalAssignedJobs: jobs, TotalRunningJobs: running}}
}

func started(runner string, jobs, running int) *scaleset.RunnerScaleSetMessage {
	message := counts(jobs, running)
	message.JobStartedMessages = []*scaleset.JobStarted{{RunnerName: runner}}
	return message
}

func ended(runner string, jobs, running int) *scaleset.RunnerScaleSetMessage {
	message := counts(jobs, running)
	message.JobCompletedMessages = []*scaleset.JobCompleted{{RunnerName: runner}}
	return message
}

func TestARepeatedMessageMakesNoSecondRunner(t *testing.T) {
	s := numbered()
	for range 2 {
		s.Apply(counts(2, 0))
		s.Balance(noon, 100)
	}
	if len(s.Runners) != 2 {
		t.Fatalf("%d runners for 2 jobs", len(s.Runners))
	}
}

func TestAJobCancelledBeforeItStartsEndsTheNewestRunner(t *testing.T) {
	s := numbered()
	for at := range 2 {
		s.Apply(counts(at+1, 0))
		s.Balance(noon.Add(time.Duration(at)*time.Second), 100)
	}
	s.Apply(ended("", 1, 0))
	s.Balance(noon, 100)
	if s.Runners["tico-1"].Ending || !s.Runners["tico-2"].Ending {
		t.Fatal("the newest runner should be the one that ends")
	}
}

func TestASpareRunnerThatGetsAJobIsKept(t *testing.T) {
	s := numbered()
	s.Apply(counts(1, 0))
	s.Balance(noon, 100)
	s.Apply(counts(0, 0))
	s.Balance(noon, 100) // it is to be stopped
	s.Apply(started("tico-1", 1, 1))
	s.Balance(noon, 100)
	if one := s.Runners["tico-1"]; !one.Started || one.Ending || len(s.Runners) != 1 {
		t.Fatalf("its job would be stopped: %+v", one)
	}
}

func TestALostEndHoldsUpNoOtherJobAndIsClearedOnceNothingRuns(t *testing.T) {
	s := numbered()
	s.Apply(counts(1, 0))
	s.Balance(noon, 100)
	s.Apply(started("tico-1", 1, 1))
	s.Runners["tico-1"].Reservation = "held"
	s.Apply(counts(1, 0)) // its job ended unseen, and another waits
	if made := s.Balance(noon, 100); len(made) != 1 || !s.Runners["tico-1"].Ending {
		t.Fatalf("made %d runners, and kept %+v", len(made), s.Runners["tico-1"])
	}
}

func TestNeverMoreRunnersThanTheSetAllows(t *testing.T) {
	s := numbered()
	s.Apply(counts(5, 0))
	for _, most := range []int{2, 1} { // lowered, and the runners there are go on
		if s.Balance(noon, most); len(s.Runners) != 2 {
			t.Fatalf("%d runners", len(s.Runners))
		}
	}
}

func TestJobsThatRunOnRunnersWeForgotGetNoSecondRunner(t *testing.T) {
	s := numbered()
	s.Apply(counts(3, 2))
	if made := s.Balance(noon, 100); len(made) != 1 {
		t.Fatalf("made %d runners for 1 waiting job", len(made))
	}
}

// Any order of jobs, lost machines and repeated messages ends with one free runner for each waiting job.
func TestFreeRunnersAlwaysMatchTheJobsThatWait(t *testing.T) {
	for seed := range uint64(300) {
		random := rand.New(rand.NewPCG(seed, 1))
		s, waiting, busy := numbered(), 0, []string{}
		for range 60 {
			var free []string
			for name, runner := range s.Runners {
				if !runner.Started && !runner.Ending {
					free = append(free, name)
				}
			}
			message := counts(waiting+len(busy), len(busy)) // the last one again
			switch pick := random.IntN(5); {
			case pick < 2:
				waiting++
				message = counts(waiting+len(busy), len(busy))
			case pick == 2 && len(free) > 0:
				waiting--
				busy = append(busy, free[random.IntN(len(free))])
				message = started(busy[len(busy)-1], waiting+len(busy), len(busy))
			case pick == 3 && len(busy) > 0:
				done := busy[0]
				busy = busy[1:]
				message = ended(done, waiting+len(busy), len(busy))
			case pick == 4 && len(free) > 0:
				delete(s.Runners, free[random.IntN(len(free))])
			}
			s.Apply(message)
			s.Balance(noon, 100)
			spare := 0
			for _, runner := range s.Runners {
				if !runner.Started && !runner.Ending {
					spare++
				}
			}
			if waiting != spare {
				t.Fatalf("seed %d: %d jobs wait for %d runners", seed, waiting, spare)
			}
		}
	}
}

func TestStateSurvivesARestartAndADamagedFileIsAnError(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	s, err := load(path, "tico")
	if err != nil {
		t.Fatal(err)
	}
	s.Apply(counts(1, 0))
	s.Balance(noon, 100)
	if err := s.save(path); err != nil {
		t.Fatal(err)
	}
	again, err := load(path, "tico")
	if err != nil || again.Jobs != 1 || !reflect.DeepEqual(s.Runners, again.Runners) {
		t.Fatalf("got %+v, %v", again, err)
	}
	if err := os.WriteFile(path, []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := load(path, "tico"); err == nil {
		t.Fatal("a damaged file was read as an empty state")
	}
}
