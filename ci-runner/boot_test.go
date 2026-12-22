package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestTheBootScriptIsValidBashAndTakesOnlyAConfig(t *testing.T) {
	script, err := bootScript("eyJhIjoiYiJ9+/_-==")
	if err != nil {
		t.Fatal(err)
	}
	check := exec.Command("bash", "-n")
	check.Stdin = strings.NewReader(script)
	if out, err := check.CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	for _, bad := range []string{"", "a'; reboot; '", "a b", "a\nb"} {
		if _, err := bootScript(bad); err == nil {
			t.Errorf("took %q", bad)
		}
	}
}

func TestAForksCodeFailsBeforeItsFirstStep(t *testing.T) {
	for event, ok := range map[string]bool{
		`{"ref":"refs/heads/main"}`:                                     true,
		`{"pull_request":{"head":{"repo":{"full_name":"Acme/App"}}}}`:   true,
		`{"pull_request":{"head":{"repo":{"full_name":"eve/app"}}}}`:    false,
		`{"pull_request":{"head":{"repo":null}}}`:                       false,
		`{"workflow_run":{"head_repository":{"full_name":"acme/app"}}}`: true,
		`{"workflow_run":{"head_repository":{"full_name":"eve/app"}}}`:  false,
		`not JSON`: false,
	} {
		path := filepath.Join(t.TempDir(), "event.json")
		if err := os.WriteFile(path, []byte(event), 0o600); err != nil {
			t.Fatal(err)
		}
		check := exec.Command("bash", "-c", noForks)
		check.Env = append(os.Environ(), "GITHUB_REPOSITORY=acme/app", "GITHUB_EVENT_PATH="+path)
		out, err := check.CombinedOutput()
		if (err == nil) != ok || strings.Contains(string(out), "::error::") == ok {
			t.Errorf("%s: %v, %s", event, err, out)
		}
	}
}
