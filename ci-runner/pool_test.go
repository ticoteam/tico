package main

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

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
		if strings.Contains(left[0], "reason") && r.URL.Path != "/v1/reserve" {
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
		place, err := pool.Want(t.Context(), Runner{Name: "tico-1-1", QueuedAt: noon, Config: "abc="})
		if place != want || (err != nil) != strings.Contains(body, "held") {
			t.Errorf("%s: got %+v, %v", body, place, err)
		}
		sent := (*asked)[0]
		if sent["work_id"] != "tico-1-1" || sent["memory_bytes"] != float64(8<<30) || sent["requires"] == nil {
			t.Errorf("sent %v", sent)
		}
	}
}

func TestARunnerIsGivenBackWhateverIsKnownAboutIt(t *testing.T) {
	const refused = `{"reason":"release_required"}`
	for name, c := range map[string]struct {
		runner  Runner
		answers map[string][]string
		calls   int
		gone    bool
	}{
		"never started":      {Runner{}, map[string][]string{"/v1/cancel": {`{"status":"released"}`}}, 1, true},
		"still stopping":     {Runner{}, map[string][]string{"/v1/cancel": {`{"status":"stopping"}`}}, 1, false},
		"had a job":          {Runner{Reservation: "a"}, map[string][]string{"/v1/release": {`{"status":"released"}`}}, 1, true},
		"reservation lost":   {Runner{}, map[string][]string{"/v1/cancel": {refused}, "/v1/ready": {`{"reservation_id":"a"}`}, "/v1/release": {`{}`}}, 3, true},
		"and lease ran out":  {Runner{}, map[string][]string{"/v1/cancel": {refused}, "/v1/ready": {`{"reason":"already_assigned"}`}}, 2, true},
	} {
		t.Run(name, func(t *testing.T) {
			pool, asked := service(t, c.answers)
			gone, err := pool.End(t.Context(), c.runner)
			if gone != c.gone || err != nil || len(*asked) != c.calls {
				t.Fatalf("got %v, %v after %v", gone, err, *asked)
			}
		})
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
