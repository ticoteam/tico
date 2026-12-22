package main

import (
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestTheAppsTokenIsKeptUntilItIsAboutToEnd(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "key.pem")
	block := &pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(key)}
	if err := os.WriteFile(path, pem.EncodeToMemory(block), 0o600); err != nil {
		t.Fatal(err)
	}
	made, lasts := 0, time.Minute
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v3/app/installations/9/access_tokens" || !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ey") {
			t.Errorf("asked for %s", r.URL.Path)
		}
		made++
		w.WriteHeader(http.StatusCreated)
		_, _ = fmt.Fprintf(w, `{"token":"t%d","expires_at":%q}`, made, time.Now().Add(lasts).Format(time.RFC3339))
	}))
	defer server.Close()
	_, token, err := Account{URL: server.URL + "/acme", ClientID: "c", InstallationID: 9, KeyFile: path}.connect(server.Client())
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"t1", "t2", "t2"} {
		if got, err := token(t.Context()); got != want || err != nil {
			t.Fatalf("got %q, %v; want %q", got, err, want)
		}
		lasts = time.Hour
	}
}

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
