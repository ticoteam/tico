package main

import (
	"fmt"
	"regexp"
)

// GitHub's one-use runner config is base64. Anything else could end the quotes in the script below.
var jitConfig = regexp.MustCompile(`^[A-Za-z0-9+/_=-]+$`)

// bootScript runs as root on a new machine: one job as the user `runner`, then the machine is gone. The provider adds the
// deadline that ends a machine whose script hangs. The image has GitHub's runner in /home/runner and Docker installed.
func bootScript(config string) (string, error) {
	if !jitConfig.MatchString(config) {
		return "", fmt.Errorf("GitHub's runner config is not base64")
	}
	return `trap 'poweroff' EXIT
usermod -aG docker runner
systemctl start docker
cd /home/runner
sudo -u runner -H env ACTIONS_RUNNER_INPUT_JITCONFIG='` + config + `' ./run.sh
`, nil
}
