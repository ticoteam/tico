package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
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
