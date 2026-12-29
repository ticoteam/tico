# Advanced installs

> **Advanced.** Docker is the only way to install and run the Tico server, and [install.md](install.md) is that path: one
> command on a Linux server. This page is for driving the wizard from your laptop, pasting cloud-init by hand, and
> putting your own front door (an AWS load balancer, say) in front of the server. Nothing here is required.

## Drive the wizard from your laptop

The setup wizard (`python3 -m setup`) normally runs on the server (`install.sh` starts it there). It can instead run on your laptop and reach the
server for you. It needs `python3` (3.10+) and a clone of the repository; the AWS option also needs `pip install boto3`
and your AWS credentials. Run it from the clone:

```
python3 -m setup            # or scripts/tico-setup
```

It asks **Where should Tico run?** and the rest of the questions are the same as in [install.md](install.md#what-the-wizard-asks):

- **A server I already have** (`--target ssh --ssh user@host`): any Linux computer you can SSH into; it installs Docker over SSH.
- **A new EC2 server on AWS** (`--target aws`, or `--cloud aws`): it creates and tags everything and prints a cost estimate.
- **A new server on Hetzner Cloud or DigitalOcean** (`--cloud hetzner|digitalocean`), through your own `hcloud` / `doctl`.
- **A one-line install command** (`--target command`): written to a private file for you to paste on any Debian or Ubuntu server.

Answers and credentials are kept in `~/.config/tico-setup/<domain>/` so a re-run resumes. `--dry-run` prints the plan. Further
flags for this mode: `--target ssh|aws|command`, `--ssh`, `--ssh-port`, `--ssh-identity`, `--aws-region`, `--aws-profile`,
`--aws-instance-type`, `--aws-os`, `--asset-prefix`, `--cloud-location`, `--cloud-size`, `--cloud-ssh-key`, `--compose-ref`.

### The AWS server

`t4g.small` (2 GiB) is enough for the server. Ubuntu 24.04 or Amazon Linux 2023 on arm64, a 30 GiB encrypted disk
(100 GiB on `m8i-flex.xlarge` or 200 GiB on `m8i-flex.2xlarge`, both x86_64),
a security group with only 80 and 443 for Caddy (nothing for a tunnel), IMDSv2 with hop limit 1 (containers cannot
reach the instance role), an Elastic IP for Caddy, and SSM instead of SSH. The `.env` is stored as an SSM SecureString
that the instance reads at boot, so it is not in the user-data. Every resource is tagged `ManagedBy=tico-setup` and
`tico-setup-name=<name>`, where the name is `--name` (lowercase letters, digits and dashes, up to 40) or, without it, made
from the domain: the role, security group and instance are `tico-<name>` and the `.env` is `/tico/<name>/env`. In an
account that only lets setup create IAM roles under a permissions boundary, pass its ARN with
`--aws-permissions-boundary`: the role is created under it, with both tags, in one call. Because the hop limit is 1, backups from the container need explicit keys: an IAM user (or R2
token) limited to the backup bucket, in `LITESTREAM_ACCESS_KEY_ID` and `LITESTREAM_SECRET_ACCESS_KEY`.

`--asset-prefix PREFIX` puts another word in place of `tico` in every AWS name, tag and path setup makes (1 to 10
lowercase letters, digits and dashes, starting with a letter; not the starts AWS keeps: `aws`, `ssm`, `sthree`, `sg`, `sg-`,
two dashes in a row). With `--asset-prefix hub --name acme`: tags
`ManagedBy=hub-setup` and `hub-setup-name=acme`, resources `hub-acme`, settings `/hub/acme/env`, backup bucket
`hub-backup-<domain>-<install id>` with user `hub-backup-acme`. It is saved with the install the first time; every later
command that changes the install (runs, `runner`, `destroy`, `backup-storage`, `owner-link`) must name it again, and is
refused before any AWS call without it or with a different one. `doctor` reads it. Names on the server itself
(`/opt/tico`, the containers, `TICO_*` settings) stay.

Setup never changes, reuses or deletes an AWS resource without both of its tags for this prefix and name: before its
first write it reads the names it will take (settings parameter, role, instance profile, backup bucket and user), and
one that something else holds stops the run with its name; pick another `--name` or `--asset-prefix`. Likewise an
existing Route 53 record for the domain that points elsewhere is left alone and named, unless it is exactly the record
set this install created (zone, name, type, TTL and values, saved with the install; a CREATE is saved before it is sent,
so one whose answer was lost is still known, and is adopted only once you confirm it with `--confirm-dns NAME`). Setup
never changes a record it did not make: it prints the exact change to make by hand in the Route 53 console, then acts
once the name is free. A record this install made that someone has since changed is no longer its own.
Setup only creates a record where none is; it replaces one in a single batch that fails if the record changed since it
was read. A record that already points at the server is left as it is and does not become setup's. (An install saved
before install ids upserts its records as before.)

Setup creates each bucket with its tags in the CreateBucket call (this needs a current boto3), never creates a name
that already exists, and refuses an existing bucket without this install's tags. An install made by an older release may
still have its empty starter plan bucket (`tico-setup-plans-...`); nothing reads it now, and you can delete it.

```
python3 -m setup destroy --domain tico.example.com --dry-run   # list what carries both tags
python3 -m setup destroy --domain tico.example.com             # asks you to type the name
```

An install keeps the AWS account and region it was made in: a later run, `runner`, `backup-storage` or `destroy` with
credentials for another account, or another `--aws-region`, is refused before anything changes. Without a saved
install id (an install from before them, or a destroy run on another computer), destroy finds what carries the two
tags for `--name` (or the domain's name), the prefix and `--aws-region` (default `us-east-1`), as it always has.

With a saved install id, destroy reads each resource again right before deleting it, in order, and deletes it only while
it carries the install's tags and is the one the install recorded; anything else is left alone and named. It refuses to
terminate an instance that would take with it any volume or network interface (DeleteOnTermination on) other than the
root volume and primary interface its launch made, releases an Elastic IP only when a fresh read shows it associated
with nothing (otherwise it says to release it by hand), and finishes an install interrupted before its role got its
inline policy.

#### What setup cannot guarantee

Under another `--asset-prefix`, setup reads a resource right before each change and refuses on any doubt, but AWS
leaves a few gaps a read cannot close:

- IAM, SSM, S3 bucket settings and Elastic IP release have no conditional writes. A resource deleted and made again
  (with the same name and tags) in the instant after setup's last read is not caught.
- In us-east-1, CreateBucket answers success for a bucket this account already owns. A bucket made under the same name
  between setup's existence check and its create is not told apart; the names carry the install's random id, so only
  someone who knows that id can make one.
- What is this install's is known only from its saved state on this computer (`~/.config/tico-setup`). If it is lost,
  cannot be read or was edited, setup stops: check by hand in the AWS console which resources the install made before
  restoring the state or deleting anything.
- Destroy records each delete before sending it, and the record stays if that call fails (an Elastic IP release
  refused, say): a later run that finds the resource gone takes it as deleted by setup, so after a failed destroy check
  in the AWS console what is left before running setup again.
- Give each install under another `--asset-prefix` its own `TICO_SETUP_HOME`: the saved state and the markers that keep
  an install in its mode live there, and one install's marker for a `--name` can refuse another install's commands.

Destroy deletes the instance and its data with it, and leaves your DNS records alone. With `--dns` (and `--domain`) it
first deletes the domain's A and AAAA records in Route 53 too, but only a record set exactly equal to one this install
saved creating; anything else is left and named. (Without a saved install id, as for an older install or a destroy run
from another computer, it deletes those that point only at this server's tagged addresses, as before.) If Route 53 can't be read, nothing at all is
deleted, so running it again is safe.

### A Linux runner computer from your laptop

```
python3 -m setup runner --server-url https://tico.example.com
```

It uses the same targets (an existing server over SSH, a new EC2 computer with no inbound ports at all, or a paste command) and
runs `ghcr.io/ticoteam/tico-runner` with a volume for logins and repositories. The one-time join code lasts 15 minutes and works
once: set `TICO_OWNER_TOKEN` (the owner's personal token) and it mints one at the last moment, or set `TICO_ENROLL_CODE`, or
paste one when asked. Plan for about 0.5-1 GiB of RAM per bot working at the same time (`t4g.medium` is the default).
Resuming an AWS install with the same name reuses its computer and waits up to five minutes for Systems Manager
before sending recovery. A registration race is retried only before the command is accepted; a failed or timed-out
command is not replayed automatically. If recovery cannot finish, setup exits unsuccessfully and keeps the computer.

Stopping or restarting the runner container (`docker stop`, `docker restart`, an update) lets running turns finish first:
it takes no new work and exits once nothing runs, interrupting what is left after 14 minutes. Stop it twice to stop at once.

```
python3 -m setup doctor --domain tico.example.com            # re-runs the checks, with a fix for each failure
python3 -m setup doctor --domain tico.example.com --runner   # also checks the runners set up from this computer
sudo ./scripts/tico-setup doctor                             # in the folder of an install made with install.sh --local
```

## Paste cloud-init by hand

`infra/cloud-init/tico-server.yaml` and `tico-runner.yaml` work on any Ubuntu 24.04 cloud that accepts cloud-init user data
(credentials and behaviour: [install.md](install.md#automation)). Edit only the block between the two `inputs` markers.

**Hetzner Cloud.** Servers > Add Server, Ubuntu 24.04, your type and location, your SSH key, a firewall allowing inbound 80
and 443 (and 22), and under **Cloud config** paste the edited file. Point the domain's `A` record at the server's IPv4; the
server waits up to 30 minutes for that record before it starts Caddy. Progress is in `/var/log/tico-setup.log`.

**DigitalOcean.** There is no "Deploy to DigitalOcean" button for this: the app-platform button deploys a repository as an App
Platform app, and no create-Droplet link accepts user data. Create > Droplets, Ubuntu 24.04, Basic, `s-1vcpu-2gb`, your SSH key,
tick **Add Initialization scripts** and paste the edited file, then Networking > Firewalls (inbound 80, 443, 22) and Reserved
IPs (assign one). Or `doctl compute droplet create ... --user-data-file`.

**A runner computer.** Edit `tico-runner.yaml` (version, `TICO_URL`, `TICO_CODE`, label), create a server of 4 GB or more with it
(`cax21` or `cx33` on Hetzner, `s-2vcpu-4gb` on DigitalOcean), and attach a firewall with no inbound rules. The join code
works once and expires after 15 minutes, so create the server right after copying it.

## Advanced: your own front door

The wizard sets up Caddy (automatic HTTPS) or a Cloudflare Tunnel, and the sign-in options in
[install.md](install.md#sign-in). If your team already has a front door, keep the Docker server and put yours in front of it.
Tico verifies who the proxy says the human is; the email must still be on the roster. Every option and its exact
behaviour is in [environments](environments.md#sign-in-options).

- **Your own HTTPS proxy, or Tailscale, with Tico's built-in sign-in:** `TICO_AUTH_PROXY=oidc`, the `TICO_OIDC_*` settings and
  `TICO_DOMAIN=<your hostname>`, with neither `caddy` nor `cloudflared` in `COMPOSE_PROFILES`. The proxy ends TLS and forwards to
  `127.0.0.1:8765` on the same server. It carries traffic only: Tico does not trust a username or email header from it.
  Steps for a small team: [Private team access with Tailscale](install.md#private-team-access-with-tailscale). To keep a
  rate limit per visitor, see [client addresses behind a proxy](configuration.md#client-addresses-behind-a-proxy).
- **Cloudflare Access in front of the tunnel:** `TICO_AUTH_PROXY=cloudflare`, `TICO_ACCESS_ISSUER`, `TICO_ACCESS_AUDIENCE`.
  Steps: [Cloudflare Tunnel](install.md#cloudflare-tunnel).
- **An AWS Application Load Balancer with Cognito:** run the server from the same compose file with no Caddy or tunnel profile
  (leave `COMPOSE_PROFILES` without `caddy` and `cloudflared`), the server publishes 8765 on `127.0.0.1` only, so add a `compose.override.yaml` that maps it to an address the load balancer can
  reach (a private IP, not `0.0.0.0` on a public interface), and give the ALB an
  authenticate-cognito action in front of a target group for that port. Add a listener rule before it that forwards
  `/healthz` with no sign-in: the desktop app reads that path to check the address is a Tico server. Set `TICO_AUTH_PROXY=aws-alb`,
  `TICO_ALB_ARN` (the load balancer's ARN), `TICO_ALB_REGION` and `TICO_PUBLIC_URL=https://<your hostname>`, and optionally
  `TICO_COGNITO_LOGOUT_URL`. Tico checks the ES256 signature of `x-amzn-oidc-data` against the ALB's ARN. Keep the server
  reachable only from the load balancer's security group; anything that can reach it directly can send that header.

Tico does not build or manage the load balancer, Cognito or the network around them.

Visuals in replies are always on. For pages and SVG to show inline they need an address of their own, apart from
the app's: `TICO_VISUAL_ORIGIN`. Without it, the server shows pictures, video and audio, and pages and SVG open in
the file viewer. See [Visuals in replies](visuals.md#self-hosting).

## Company page on its own domain

The Company page is retired, and the wizard no longer takes `--reader-origin`. An install that saved one still loads
its settings; the next run writes no `TICO_READER_ORIGIN`. Delete the page host's DNS record if you made one.
