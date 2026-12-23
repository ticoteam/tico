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
	// The image's PATH, not sudo's shorter one: jobs look for cargo and more there.
	if !strings.Contains(script, "path=$(. /etc/environment; echo \"$PATH\")\nsudo -u runner -H env PATH=\"$path\" ") {
		t.Error("the runner does not get the image's PATH")
	}
	for _, bad := range []string{"", "a'; reboot; '", "a b", "a\nb"} {
		if _, err := bootScript(bad); err == nil {
			t.Errorf("took %q", bad)
		}
	}
}

func TestTheJobGetsTheWholeDisk(t *testing.T) {
	here := t.TempDir()
	log := filepath.Join(here, "log")
	for name, script := range map[string]string{
		"findmnt":   "echo /dev/nvme0n1p1",
		"lsblk":     `[ "$3" = /dev/nvme0n1p1 ] && echo nvme0n1`,
		"growpart":  `echo "growpart $*" >>"$LOG"`,
		"resize2fs": `echo "resize2fs $*" >>"$LOG"`,
	} {
		if err := os.WriteFile(filepath.Join(here, name), []byte("#!/bin/bash\n"+script+"\n"), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	run := exec.Command("bash", "-c", growDisk)
	run.Env = append(os.Environ(), "LOG="+log, "PATH="+here+":"+os.Getenv("PATH"))
	if out, err := run.CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	got, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	if want := "growpart /dev/nvme0n1 1\nresize2fs /dev/nvme0n1p1\n"; string(got) != want {
		t.Fatalf("got %q", got)
	}
}

func TestTheRunnerIsStoppedOnlyAfterAWSTakesTheMachineBack(t *testing.T) {
	here := t.TempDir()
	log := filepath.Join(here, "log")
	// Stand-ins: AWS has no notice at the first look, and one at the second.
	for name, script := range map[string]string{
		"curl": `case "$*" in
*api/token*) echo key ;;
*"token: key"*instance-action*) echo look >>"$LOG"; [ "$(grep -c look "$LOG")" = 2 ] ;;
*) exit 1 ;;
esac`,
		"sleep": `echo "sleep $*" >>"$LOG"`,
		"pkill": `echo "pkill $*" >>"$LOG"`,
	} {
		if err := os.WriteFile(filepath.Join(here, name), []byte("#!/bin/bash\n"+script+"\n"), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	run := exec.Command("bash", "-c", onReclaim)
	run.Env = append(os.Environ(), "LOG="+log, "PATH="+here+":"+os.Getenv("PATH"))
	if out, err := run.CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	got, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	if want := "look\nsleep 5\nlook\nsleep 60\npkill -INT -x Runner.Listener\n"; string(got) != want {
		t.Fatalf("got %q", got)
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
		// A stand-in for end-runner.sh: the real one would kill every process of this user.
		here := filepath.Dir(path)
		hook, stopped := filepath.Join(here, "no-forks.sh"), filepath.Join(here, "stopped")
		stop := filepath.Join(here, "end-runner.sh")
		for name, script := range map[string]string{hook: noForks, stop: "#!/bin/bash\ntouch '" + stopped + "'\n"} {
			if err := os.WriteFile(name, []byte(script), 0o700); err != nil {
				t.Fatal(err)
			}
		}
		check := exec.Command(hook)
		check.Env = append(os.Environ(), "GITHUB_REPOSITORY=acme/app", "GITHUB_EVENT_PATH="+path)
		out, err := check.CombinedOutput()
		if (err == nil) != ok || strings.Contains(string(out), "::error::") == ok {
			t.Errorf("%s: %v, %s", event, err, out)
		}
		if _, err := os.Stat(stopped); (err != nil) != ok {
			t.Errorf("%s: runner ended is %v", event, err == nil)
		}
	}
}
