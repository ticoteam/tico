package main

import (
	"fmt"
	"regexp"
)

// GitHub's one-use runner config is base64. Anything else could end the quotes in the script below.
var jitConfig = regexp.MustCompile(`^[A-Za-z0-9+/_=-]+$`)

// noForks runs on the machine before the first step of its job, and fails the job when its code comes from a fork. A fork
// can write any runs-on in its own pull request, and GitHub assigns the job without asking. A deleted fork has no name.
const noForks = `#!/bin/bash
jq -e --arg own "$GITHUB_REPOSITORY" '[
  (.pull_request | select(. != null) | .head.repo.full_name),
  (.workflow_run | select(. != null) | .head_repository.full_name)
] | all(. != null and ascii_downcase == ($own | ascii_downcase))' "$GITHUB_EVENT_PATH" >/dev/null && exit 0
echo "::error::These machines do not run code from a fork. Push the branch to $GITHUB_REPOSITORY."
exit 1
`

// bootScript runs as root on a new machine: one job as the user runner, then the machine is gone. The provider adds the
// deadline that ends a machine whose script hangs. The image has GitHub's runner in /home/runner and Docker installed.
func bootScript(config string) (string, error) {
	if !jitConfig.MatchString(config) {
		return "", fmt.Errorf("GitHub's runner config is not base64")
	}
	return `trap 'poweroff' EXIT
cat > /opt/no-forks.sh <<'END'
` + noForks + `END
chmod 755 /opt/no-forks.sh
usermod -aG docker runner
systemctl start docker
cd /home/runner
sudo -u runner -H env ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/no-forks.sh ACTIONS_RUNNER_INPUT_JITCONFIG='` + config + `' ./run.sh
`, nil
}
