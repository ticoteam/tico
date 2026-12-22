package main

import (
	"math/rand/v2"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"github.com/actions/scaleset"
)

var noon = time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)

func base(id int64) scaleset.JobMessageBase {
	return scaleset.JobMessageBase{
		RunnerRequestID: id, OwnerName: "acme", RepositoryName: "app", QueueTime: noon.Add(time.Duration(id) * time.Second),
	}
}

func assigned(ids ...int64) *scaleset.RunnerScaleSetMessage {
	message := &scaleset.RunnerScaleSetMessage{}
	for _, id := range ids {
		message.JobAssignedMessages = append(message.JobAssignedMessages, &scaleset.JobAssigned{JobMessageBase: base(id)})
	}
	return message
}

func started(id int64, runner string) *scaleset.RunnerScaleSetMessage {
	return &scaleset.RunnerScaleSetMessage{JobStartedMessages: []*scaleset.JobStarted{{RunnerName: runner, JobMessageBase: base(id)}}}
}

func completed(id int64, runner string) *scaleset.RunnerScaleSetMessage {
	return &scaleset.RunnerScaleSetMessage{JobCompletedMessages: []*scaleset.JobCompleted{{RunnerName: runner, JobMessageBase: base(id)}}}
}

func TestARepeatedMessageMakesNoSecondRunner(t *testing.T) {
	s := newState("tico")
	for range 2 {
		s.Apply(assigned(1, 2), noon)
		s.Balance()
	}
	if len(s.Runners) != 2 {
		t.Fatalf("%d runners for 2 jobs", len(s.Runners))
	}
}

func TestAJobWhoseRunnerTookAnotherJobStillGetsOne(t *testing.T) {
	s := newState("tico")
	s.Apply(assigned(1, 2), noon)
	made := s.Balance()
	s.Apply(started(2, made[0].Name), noon) // job 1's runner takes job 2
	delete(s.Runners, made[1].Name)         // job 2's runner is lost
	again := s.Balance()
	if len(again) != 1 || again[0].Name == made[0].Name || again[0].Name == made[1].Name {
		t.Fatalf("job 1 is stuck without a new runner: %v", again)
	}
}

func TestAJobCancelledBeforeItStartsEndsOneRunner(t *testing.T) {
	s := newState("tico")
	s.Apply(assigned(1, 2), noon)
	made := s.Balance()
	s.Apply(completed(1, ""), noon)
	s.Balance()
	if made[0].Ending || !made[1].Ending {
		t.Fatal("the newest runner should be the one that ends")
	}
	s.Apply(assigned(1), noon) // an old message again
	if added := s.Balance(); len(added) != 0 {
		t.Fatalf("a finished job came back: %v", added)
	}
}

// Any order of messages, repeats and lost machines ends with exactly one free runner for each waiting job.
func TestRunnersAlwaysMatchTheJobsThatWait(t *testing.T) {
	for seed := range uint64(300) {
		random := rand.New(rand.NewPCG(seed, 1))
		s := newState("tico")
		for range 60 {
			id := random.Int64N(12) + 1
			var free []string
			for name, runner := range s.Runners {
				if !runner.Started && !runner.Ending {
					free = append(free, name)
				}
			}
			job := s.Jobs[id]
			switch random.IntN(5) {
			case 0, 1:
				s.Apply(assigned(id), noon)
			case 2:
				if len(free) > 0 && job != nil && job.Runner == "" {
					s.Apply(started(id, free[random.IntN(len(free))]), noon)
				}
			case 3:
				if job != nil {
					s.Apply(completed(id, job.Runner), noon)
				}
			case 4:
				if len(free) > 0 {
					delete(s.Runners, free[random.IntN(len(free))])
				}
			}
			s.Balance()
			waiting, spare := 0, 0
			for _, job := range s.Jobs {
				if job.Runner == "" {
					waiting++
				}
			}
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
	s.Apply(assigned(1), noon)
	s.Balance()
	if err := s.save(path); err != nil {
		t.Fatal(err)
	}
	again, err := load(path, "tico")
	if err != nil || !reflect.DeepEqual(s, again) {
		t.Fatalf("got %+v, %v", again, err)
	}
	if err := os.WriteFile(path, []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := load(path, "tico"); err == nil {
		t.Fatal("a damaged file was read as an empty state")
	}
}
