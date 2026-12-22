package main

import (
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const busy = `{"reason":"busy"}`

// service answers each path with a status and a body, in turn; the last one repeats.
func service(t *testing.T, answers map[string][]string) (*Pool, *[]map[string]any) {
	path := filepath.Join(t.TempDir(), "s")
	socket, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	var asked []map[string]any
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body := map[string]any{}
		_ = json.NewDecoder(r.Body).Decode(&body)
		body["path"] = r.URL.Path
		asked = append(asked, body)
		left := answers[r.URL.Path]
		if len(left) == 0 {
			t.Errorf("not expected: %s", r.URL.Path)
			return
		}
		if len(left) > 1 {
			answers[r.URL.Path] = left[1:]
		}
		if left[0] == busy {
			w.WriteHeader(http.StatusServiceUnavailable)
		} else if strings.Contains(left[0], "reason") && r.URL.Path != "/v1/reserve" {
			w.WriteHeader(http.StatusConflict)
		}
		_, _ = io.WriteString(w, left[0])
	})}
	go func() { _ = server.Serve(socket) }()
	t.Cleanup(func() { _ = server.Close() })
	return newPool("ci", path, Shape{CPUs: 2, MemoryGB: 8, DiskGB: 30}), &asked
}

func TestWhatTheServiceAnswersAboutAMachine(t *testing.T) {
	for body, want := range map[string]Place{
		`{"status":"starting","entry_id":"spot","request_id":"r1"}`:              {Request: "r1"},
		`{"status":"waiting","reason":"rent_delay","retry_at":5}`:                {Why: "rent_delay"},
		`{"status":"blocked","reason":"daily_limit","retry_at":5}`:               {Why: "daily_limit"},
		`{"status":"blocked","reason":"no_room","retry_at":null}`:                {Why: "no_room", Over: true},
		`{"status":"held","reservation_id":"a","runner_id":"b","expires_at":10}`: {},
	} {
		pool, asked := service(t, map[string][]string{"/v1/reserve": {body}})
		place, err := pool.Want(t.Context(), Runner{Name: "tico-1", QueuedAt: noon, Config: "abc="})
		if place != want || (err != nil) != strings.Contains(body, "held") {
			t.Errorf("%s: got %+v, %v", body, place, err)
		}
		sent := (*asked)[0]
		if sent["work_id"] != "tico-1" || sent["memory_bytes"] != float64(8<<30) || sent["requires"] == nil {
			t.Errorf("sent %v", sent)
		}
	}
}

func TestARunnerIsGivenBackWhateverIsKnownAboutIt(t *testing.T) {
	const (
		freed   = `{"status":"released"}`
		started = `{"reason":"release_required","reservation_id":"a","machine_epoch":"n"}`
		another = `{"reason":"release_required","reservation_id":"a","machine_epoch":"m"}`
	)
	for name, c := range map[string]struct {
		held    string
		answers map[string][]string
		calls   int
		gone    bool
		fails   bool
	}{
		"never started":    {"", map[string][]string{"/v1/cancel": {freed}}, 1, true, false},
		"still stopping":   {"", map[string][]string{"/v1/cancel": {`{"status":"stopping"}`}}, 1, false, false},
		"had a job":        {"a", map[string][]string{"/v1/release": {freed}}, 1, true, false},
		"reservation lost": {"", map[string][]string{"/v1/cancel": {started}, "/v1/release": {freed}}, 2, true, false},
		"another machine":  {"", map[string][]string{"/v1/cancel": {another}}, 1, false, true},
	} {
		t.Run(name, func(t *testing.T) {
			pool, asked := service(t, c.answers)
			gone, err := pool.End(t.Context(), Runner{Name: "n", Reservation: c.held})
			if gone != c.gone || (err != nil) != c.fails || len(*asked) != c.calls {
				t.Fatalf("got %v, %v after %v", gone, err, *asked)
			}
			if last := (*asked)[c.calls-1]; last["path"] == "/v1/release" && last["reservation_id"] != "a" {
				t.Fatalf("released %v", last)
			}
		})
	}
}

func TestABusyServiceIsAskedAgainAtOnce(t *testing.T) {
	pool, asked := service(t, map[string][]string{"/v1/reserve": {busy, busy, `{"status":"starting","request_id":"r1"}`}})
	place, err := pool.Want(t.Context(), Runner{Name: "a", QueuedAt: noon, Config: "abc="})
	if err != nil || place.Request != "r1" || len(*asked) != 3 {
		t.Fatalf("got %+v, %v after %d requests", place, err, len(*asked))
	}
}

func TestAStartingMachineIsAskedAboutNowAndThen(t *testing.T) {
	pool, asked := service(t, map[string][]string{"/v1/reserve": {`{"status":"starting","request_id":"r1"}`}})
	runner := Runner{Name: "a", QueuedAt: noon, Config: "abc="}
	for range 3 {
		place, err := pool.Want(t.Context(), runner)
		if err != nil || place.Request != "r1" {
			t.Fatalf("got %+v, %v", place, err)
		}
		runner.Request = place.Request
	}
	if len(*asked) != 1 {
		t.Fatalf("asked %d times", len(*asked))
	}
	pool.asked.Store("a", time.Now().Add(-checkEvery))
	if _, err := pool.Want(t.Context(), runner); err != nil || len(*asked) != 2 {
		t.Fatalf("asked %d times, %v", len(*asked), err)
	}
}

func TestALapsedLeaseIsNoTroubleAndRenewalsArePaced(t *testing.T) {
	pool, asked := service(t, map[string][]string{"/v1/renew": {`{"reason":"invalid_transition"}`}})
	for range 3 {
		if err := pool.Renew(t.Context(), Runner{Name: "a", Reservation: "b"}); err != nil {
			t.Fatal(err)
		}
	}
	if len(*asked) != 1 {
		t.Fatalf("asked %d times", len(*asked))
	}
}

func TestAReleaseThatGetsNoAnswerHoldsUpNoRunningJob(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s")
	socket, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	asked, stuck := make(chan struct{}), make(chan struct{})
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/release" {
			close(asked)
			<-stuck
		}
		_, _ = io.WriteString(w, `{"reservation_id":"a"}`)
	})}
	go func() { _ = server.Serve(socket) }()
	defer server.Close()
	pool := newPool("ci", path, Shape{CPUs: 2, MemoryGB: 8, DiskGB: 30})
	ended := make(chan error, 1)
	go func() {
		_, err := pool.End(t.Context(), Runner{Name: "old", Reservation: "x"})
		ended <- err
	}()
	<-asked
	kept := make(chan error, 2)
	ctx, done := context.WithTimeout(t.Context(), 10*time.Second)
	defer done()
	go func() { kept <- pool.Renew(ctx, Runner{Name: "busy", Reservation: "a"}) }()
	go func() {
		_, err := pool.Ready(ctx, Runner{Name: "new", Request: "r"})
		kept <- err
	}()
	for range 2 {
		select {
		case err := <-kept:
			if err != nil {
				t.Error(err)
			}
		case <-ctx.Done():
			t.Fatal("a running job waited for the release")
		}
	}
	close(stuck)
	if err := <-ended; err != nil {
		t.Fatal(err)
	}
}

func TestMachinesAreAskedForAndGivenBackTogether(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s")
	socket, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	const each = 5
	asked, answer := make(chan struct{}, 2*each), make(chan struct{})
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		asked <- struct{}{}
		<-answer
		_, _ = io.WriteString(w, `{"status":"waiting"}`)
	})}
	go func() { _ = server.Serve(socket) }()
	defer server.Close()
	defer close(answer)
	pool := newPool("ci", path, Shape{CPUs: 8, MemoryGB: 32, DiskGB: 80})
	for n := range each {
		name := string(rune('a' + n))
		go func() { _, _ = pool.Want(t.Context(), Runner{Name: name, QueuedAt: noon, Config: "abc="}) }()
		go func() { _, _ = pool.End(t.Context(), Runner{Name: name, Reservation: "r"}) }()
	}
	late := time.After(10 * time.Second)
	for n := range 2 * each {
		select {
		case <-asked:
		case <-late:
			t.Fatalf("only %d of %d requests reached the service before it answered one", n, 2*each)
		}
	}
}
