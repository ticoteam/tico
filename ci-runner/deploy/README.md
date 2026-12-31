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

AWS access comes from the computer's own role. It needs `pricing:GetProducts` and, for EC2, `RunInstances`, `CreateTags`,
`TerminateInstances`, `DescribeInstances`, `DescribeImages`, `DescribeSpotPriceHistory` and
`DescribeSpotInstanceRequests`. Limit starting and ending to machines tagged `ManagedBy=tico-compute`. Without the last
one the pool still works, but it can start a job where AWS just took a machine back.

## Install and update

On Ubuntu, as root, with the files above in `/etc/tico-ci/NAME`:

    ./install.sh COMMIT

It builds that commit of `ticoteam/tico`, reads every company's settings with it, and only then replaces the running
version and restarts the services. Running jobs go on. It makes each company's user and gives it its folder. To go back,
install the commit from before. The state is in `/var/lib/tico-ci-NAME`.

Give job machines a security group that lets nothing in, themselves included. AWS's default group lets its machines reach
each other.

## Use it, and go back

A workflow names a runner set in `runs-on`. Put the choice behind two organization variables, so one change moves every
job:

| Variable | What it does |
| --- | --- |
| `TICO_CI_POOL` | `true` uses the pool. Anything else sends every job back to GitHub's runners |
| `TICO_CI_HOSTED` | Public repositories use GitHub's free runners first. `false` sends them to the pool too |

One line then works in public and private repositories alike:

    runs-on: ${{ vars.TICO_CI_POOL == 'true' && (vars.TICO_CI_HOSTED == 'false' || github.event.repository.visibility != 'public') && 'tico-2cpu-x64' || 'ubuntu-24.04' }}

A scheduled run does not say whether its repository is public, so it uses the pool.

GitHub gives no job of a public repository to a runner group unless the group allows it. Leave the default group as it
is. Make another group for that one repository, allow public repositories there, and limit it to the workflow files that
need it, on `main`: then no pull request reaches these machines. Name the group in the set's `runner_group`. A
repository that is made again under the same name is a new one to GitHub: add it to the group, or its jobs wait for ever.

## Watch it

GitHub keeps a job queued for a day when its runner set has no listener, so someone must hear when a service stops.
Every five minutes `health.py` tells CloudWatch how many services are down, how many runner sets have had jobs but no
machine, or no word from GitHub, for 15 minutes, and how full the disk is. `health-alarms.yaml` makes the alarms and
lets the computer's role send the numbers. GitHub does not tell the listener about a job that its runner group may not
take. Name the public repository, as `OWNER/REPO`, in `/etc/tico-ci/public-repos`, and `health.py` also looks at its
queue. An alarm also goes off when the computer says nothing, and AWS restarts a computer that hangs:

    aws cloudformation deploy --stack-name tico-ci-health --template-file health-alarms.yaml \
      --capabilities CAPABILITY_IAM --parameter-overrides HostRoleName=ROLE HostInstanceId=ID SubscriberAccount=ACCOUNT

Then subscribe something that people read to the topic `tico-ci-health`, and test it once with
`aws cloudwatch set-alarm-state`.
