# Running the CI pool

One small Linux computer runs two services for each company: `tico-ci-compute@NAME` rents machines, and
`tico-ci-listener@NAME` takes jobs from GitHub. Jobs never run on this computer, and its keys never reach a job's machine.
2 CPUs and 2 GB are enough.

Each company has its own user, `tico-ci-NAME`, and its own folder `/etc/tico-ci/NAME` (mode 0700, owned by that user):

| File | What it holds |
| --- | --- |
| `compute.json` | The pool: its places in order, limits and AWS network (`backend/compute_main.py` shows one) |
| `listener.json` | The GitHub app, and one runner set for each machine size (`Config` in `ci-runner/main.go`) |
| `app.pem` | The GitHub app's key, mode 0600 |

The GitHub app is private to one organization, with no webhook. It needs the organization permission "Self-hosted runners"
(read and write). With the repository permissions "Actions" (read and write) and "Checks" (read), the listener also starts
a pull request's failed jobs again when AWS took back a Spot machine under one of them, up to twice. Without those two,
such a job stays failed. Runs of forks, pushes and deploys are never started again.

Companies can share an AWS account. `aws.owner` in `compute.json` is what keeps them apart: a service lists and ends only
machines tagged `tico-owner` with its own name. Give each service its own, such as `NAME-ci`, and never change it while
machines run, or it loses sight of them. The spending limits are each service's own.

AWS access comes from the computer's own role. It needs `ec2:RunInstances`, `CreateTags`, `TerminateInstances`,
`Describe*` and `pricing:GetProducts`.

## Install

    /opt/tico-ci/backend      this repository's backend folder
    /opt/tico-ci/venv         Python 3.15 with pydantic and boto3, at the versions in backend/requirements.txt
    /opt/tico-ci/ci-runner    the listener, built from ci-runner/

    cp ci-runner/deploy/*.service /etc/systemd/system/ && systemctl daemon-reload
    systemctl enable --now tico-ci-compute@NAME tico-ci-listener@NAME

The state is in `/var/lib/tico-ci-NAME`. Update by replacing the files in `/opt/tico-ci` and restarting both services;
running jobs go on.

## Use it, and go back

A workflow names a runner set in `runs-on`. Put the choice behind an organization variable, so one change moves every
job back to its old runners:

    runs-on: ${{ vars.TICO_CI_POOL == 'true' && 'tico-2cpu-x64' || 'ubuntu-24.04' }}

GitHub keeps a job queued for a day when its runner set has no listener, so watch both services.
