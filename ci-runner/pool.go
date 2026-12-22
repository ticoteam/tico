package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"sync"
	"time"
)

// Pool asks the compute service on this computer for machines, over its private socket (backend/compute_service.py).
// The runner's name is the work ID and the machine's epoch: neither is ever used twice.
type Pool struct {
	ID    string
	Shape Shape
	http  *http.Client

	// The service answers one request at a time and starting a machine is slow. One request of each kind at once means
	// keeping a machine waits behind at most one start of each size.
	asking, keeping sync.Mutex
	renewed         sync.Map // name to the time of its last renewal
}

// Shape is the machine a job gets.
type Shape struct {
	CPUs     int      `json:"cpus"`
	MemoryGB int      `json:"memory_gb"`
	DiskGB   int      `json:"disk_gb"`
	Requires []string `json:"requires"`
}

const renewEvery = 30 * time.Second

func newPool(id, socket string, shape Shape) *Pool {
	dial := func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}
	return &Pool{ID: id, Shape: shape, http: &http.Client{
		Timeout:   3 * time.Minute,
		Transport: &http.Transport{DialContext: dial, DisableKeepAlives: true},
	}}
}

// refusal is the service's 409. When a machine must be released and not cancelled, it names what to release.
type refusal struct {
	Reason      string `json:"reason"`
	Reservation string `json:"reservation_id"`
	Epoch       string `json:"machine_epoch"`
}

func (r refusal) Error() string { return "the compute service refused: " + r.Reason }

func (p *Pool) post(ctx context.Context, path string, body, answer any) error {
	data, err := json.Marshal(body)
	if err != nil {
		return err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://compute"+path, bytes.NewReader(data))
	if err != nil {
		return err
	}
	response, err := p.http.Do(request)
	if err != nil {
		return fmt.Errorf("ask the compute service: %w", err)
	}
	defer response.Body.Close()
	data, err = io.ReadAll(io.LimitReader(response.Body, 1<<16))
	if err != nil {
		return fmt.Errorf("read the compute service's answer: %w", err)
	}
	if response.StatusCode == http.StatusConflict {
		var no refusal
		_ = json.Unmarshal(data, &no)
		return no
	}
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("the compute service answered %d to %s", response.StatusCode, path)
	}
	return json.Unmarshal(data, answer)
}

func (p *Pool) Want(ctx context.Context, runner Runner) (Place, error) {
	boot, err := bootScript(runner.Config)
	if err != nil {
		return Place{}, err
	}
	p.asking.Lock()
	defer p.asking.Unlock()
	var answer struct {
		Status    string `json:"status"`
		RequestID string `json:"request_id"`
		Reason    string `json:"reason"`
		RetryAt   *int64 `json:"retry_at"`
	}
	err = p.post(ctx, "/v1/reserve", map[string]any{
		"pool_id": p.ID, "kind": "ci", "work_id": runner.Name, "generation": 0, "queued_at": runner.QueuedAt.Unix(),
		"cpu_millis": p.Shape.CPUs * 1000, "memory_bytes": int64(p.Shape.MemoryGB) << 30,
		"disk_bytes": int64(p.Shape.DiskGB) << 30, "requires": append([]string{}, p.Shape.Requires...), "boot": boot,
	}, &answer)
	switch {
	case err != nil:
		return Place{}, err
	case answer.Status == "starting" && answer.RequestID != "":
		return Place{Request: answer.RequestID}, nil
	case answer.Status == "waiting", answer.Status == "blocked" && answer.RetryAt != nil:
		return Place{Why: answer.Reason}, nil
	case answer.Status == "blocked":
		return Place{Why: answer.Reason, Over: true}, nil
	default:
		return Place{}, fmt.Errorf("the compute service answered %q, which this listener does not know", answer.Status)
	}
}

func (p *Pool) Ready(ctx context.Context, runner Runner) (string, error) {
	p.keeping.Lock()
	defer p.keeping.Unlock()
	var answer struct {
		ReservationID string `json:"reservation_id"`
	}
	err := p.post(ctx, "/v1/ready", map[string]any{"request_id": runner.Request, "machine_epoch": runner.Name}, &answer)
	if err == nil && answer.ReservationID == "" {
		err = fmt.Errorf("the compute service gave no reservation")
	}
	return answer.ReservationID, err
}

func (p *Pool) operate(ctx context.Context, path string, runner Runner) error {
	var answer struct{}
	return p.post(ctx, path, map[string]any{
		"reservation_id": runner.Reservation, "machine_epoch": runner.Name, "operation_id": rand.Text(),
	}, &answer)
}

// Renew is refused once a lease has lapsed. The machine still finishes its job and is still given back, so that is fine.
func (p *Pool) Renew(ctx context.Context, runner Runner) error {
	if last, ok := p.renewed.Load(runner.Name); ok && time.Since(last.(time.Time)) < renewEvery {
		return nil
	}
	p.keeping.Lock()
	defer p.keeping.Unlock()
	err := p.operate(ctx, "/v1/renew", runner)
	if _, refused := err.(refusal); err != nil && !refused {
		return err
	}
	p.renewed.Store(runner.Name, time.Now())
	return nil
}

func (p *Pool) End(ctx context.Context, runner Runner) (bool, error) {
	p.keeping.Lock()
	defer p.keeping.Unlock()
	if runner.Reservation == "" {
		var answer struct{ Status string }
		err := p.post(ctx, "/v1/cancel", map[string]any{"kind": "ci", "work_id": runner.Name, "generation": 0}, &answer)
		no, refused := err.(refusal)
		if !refused {
			return err == nil && answer.Status == "released", err
		}
		// Its job started and the answer to Ready was lost.
		if no.Reason != "release_required" || no.Reservation == "" || no.Epoch != runner.Name {
			return false, fmt.Errorf("could not cancel %s: %w", runner.Name, err)
		}
		runner.Reservation = no.Reservation
	}
	if err := p.operate(ctx, "/v1/release", runner); err != nil {
		return false, err
	}
	p.renewed.Delete(runner.Name)
	return true, nil
}
