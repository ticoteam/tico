package main

import (
	"os/exec"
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
