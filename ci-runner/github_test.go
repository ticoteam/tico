package main

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestAConfigThatCannotWorkIsRefused(t *testing.T) {
	const good = `{"github_url":"https://github.com/acme","token_file":"t","socket":"s","pool":"ci","state":"d",
		"sets":[{"name":"tico-2cpu","most":3,"cpus":2,"memory_gb":8,"disk_gb":30,"requires":["arch=x64"]}]}`
	for name, c := range map[string]struct {
		text string
		ok   bool
	}{
		"good":             {good, true},
		"no sign-in":       {strings.Replace(good, `"token_file":"t",`, "", 1), false},
		"a misspelled key": {strings.Replace(good, `"most"`, `"max"`, 1), false},
		"a path as a name": {strings.Replace(good, "tico-2cpu", "../x", 1), false},
		"no memory":        {strings.Replace(good, `"memory_gb":8,`, "", 1), false},
	} {
		path := filepath.Join(t.TempDir(), "config.json")
		if err := os.WriteFile(path, []byte(c.text), 0o600); err != nil {
			t.Fatal(err)
		}
		if config, err := readConfig(path); (err == nil) != c.ok || (c.ok && config.Sets[0].CPUs != 2) {
			t.Errorf("%s: got %+v, %v", name, config, err)
		}
	}
}

func TestASetCanBeInItsOwnRunnerGroup(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	const size = `"most":1,"cpus":8,"memory_gb":32,"disk_gb":80`
	text := `{"github_url":"https://github.com/acme","token_file":"t","socket":"s","pool":"ci","state":"d","runner_group":"ours",
		"sets":[{"name":"private",` + size + `},{"name":"public",` + size + `,"runner_group":"public repository"}]}`
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	config, err := readConfig(path)
	if err != nil || config.Sets[0].Group != "ours" || config.Sets[1].Group != "public repository" {
		t.Errorf("got %+v, %v", config, err)
	}
}

// deadConn is a connection whose other side went away without a word: nothing arrives, and writing seems to work.
type deadConn struct {
	net.Conn
	dead atomic.Bool
}

func (c *deadConn) Read(p []byte) (int, error) {
	for {
		if n, err := c.Conn.Read(p); err != nil || !c.dead.Load() {
			return n, err
		}
	}
}

func (c *deadConn) Write(p []byte) (int, error) {
	if c.dead.Load() {
		return len(p), nil
	}
	return c.Conn.Write(p)
}

func TestADeadConnectionIsReplaced(t *testing.T) {
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	server.EnableHTTP2 = true
	server.StartTLS()
	defer server.Close()

	client := clientThatNotices(100*time.Millisecond, 200*time.Millisecond)
	transport := client.Transport.(*http.Transport)
	defer transport.CloseIdleConnections()
	transport.TLSClientConfig.RootCAs = server.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs
	made := make(chan *deadConn, 10)
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		conn, err := new(net.Dialer).DialContext(ctx, network, address)
		if err != nil {
			return nil, err
		}
		wrapped := &deadConn{Conn: conn}
		made <- wrapped
		return wrapped, nil
	}
	ctx, done := context.WithTimeout(t.Context(), 10*time.Second)
	defer done()
	get := func() error {
		request, err := http.NewRequestWithContext(ctx, http.MethodGet, server.URL, http.NoBody)
		if err != nil {
			return err
		}
		response, err := client.Do(request)
		if err != nil {
			return err
		}
		if response.ProtoMajor != 2 {
			t.Fatalf("got %s: the test needs HTTP/2, which GitHub speaks", response.Proto)
		}
		return response.Body.Close()
	}
	if err := get(); err != nil {
		t.Fatal(err)
	}
	(<-made).dead.Store(true)
	// The request on the dead connection may fail; the ones after it use a new connection.
	for err := get(); err != nil; err = get() {
		if ctx.Err() != nil {
			t.Fatalf("still using the dead connection: %v", err)
		}
	}
}
