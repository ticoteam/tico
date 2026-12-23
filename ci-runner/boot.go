package main

import (
	"fmt"
	"regexp"
)

// GitHub's one-use runner config is base64. Anything else could end the quotes in the script below.
var jitConfig = regexp.MustCompile(`^[A-Za-z0-9+/_=-]+$`)

// noForks runs on the machine before the first step of its job, and ends the runner when the job's code comes from a fork.
// A fork can write any runs-on in its own pull request, and GitHub assigns the job without asking. Failing here is not
// enough: a step with `if: always()` would still run. A deleted fork has no name.
const noForks = `#!/bin/bash
jq -e --arg own "$GITHUB_REPOSITORY" '[
  (.pull_request | select(. != null) | .head.repo.full_name),
  (.workflow_run | select(. != null) | .head_repository.full_name)
] | all(. != null and ascii_downcase == ($own | ascii_downcase))' "$GITHUB_EVENT_PATH" >/dev/null && exit 0
echo "::error::These machines do not run code from a fork. Push the branch to $GITHUB_REPOSITORY."
"$(dirname "$0")/end-runner.sh"
exit 1
`

// endRunner kills everything of the user runner, the job and GitHub's runner included. The boot script is root's: it sees
// run.sh end and turns the machine off. The wait lets the message above reach the job's log.
const endRunner = `#!/bin/bash
[ "$(id -un)" = runner ] || exit 1
sleep 3
kill -KILL -1
`

// onReclaim runs as root beside the job. AWS says two minutes ahead that it takes a Spot machine back. The job gets half of
// that time to end by itself. Then GitHub's runner is stopped first, so that it can still tell GitHub why the job failed:
// without this everything is killed at once, and the job looks like one that failed by itself (see Reruns).
const onReclaim = `#!/bin/bash
aws=http://169.254.169.254/latest
until key=$(curl -sf -m 2 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' $aws/api/token) &&
  curl -sf -m 2 -H "X-aws-ec2-metadata-token: $key" $aws/meta-data/spot/instance-action; do
  sleep 5
done
sleep 60
pkill -INT -x Runner.Listener
`

// growDisk gives the job the whole disk its runner set asks for. The image's own file system is 30 GB, and nothing in the
// image makes it larger. It takes about 7 seconds, so it runs beside the job's start; growing a disk in use is safe.
const growDisk = `#!/bin/bash
root=$(findmnt -no SOURCE /)
growpart "/dev/$(lsblk -no PKNAME "$root")" "${root##*[!0-9]}"
resize2fs "$root"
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
cat > /opt/end-runner.sh <<'END'
` + endRunner + `END
cat > /opt/on-reclaim.sh <<'END'
` + onReclaim + `END
cat > /opt/grow-disk.sh <<'END'
` + growDisk + `END
chmod 755 /opt/no-forks.sh /opt/end-runner.sh /opt/on-reclaim.sh /opt/grow-disk.sh
/opt/grow-disk.sh &
/opt/on-reclaim.sh &
usermod -aG docker runner
systemctl start docker
cd /home/runner
# sudo puts its own short PATH in place of the image's, which also has cargo, pipx and more.
path=$(. /etc/environment; echo "$PATH")
sudo -u runner -H env PATH="$path" ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/no-forks.sh ACTIONS_RUNNER_INPUT_JITCONFIG='` + config + `' ./run.sh
`, nil
}
