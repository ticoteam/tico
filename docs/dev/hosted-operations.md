# Operating what Tico hosts

Notes for the people who run Tico's own hosted installs and public demo, and how a runner's claims survive a slow turn.
To run your own server you need none of this: see [Install](../install.md) and [Advanced installs](../install-advanced.md).

## Apply hosted visual configuration on the same installation

The optional operator protocol `tico-hosted-assets-v1` changes only `TICO_VISUAL_ORIGIN`,
`TICO_CADDY_VISUALS` and `TICO_VISUAL_SAME_ORIGIN` on an existing hosted EC2 installation.
The trusted Hosting owner supplies the persisted operation/revision/nonce, company/workspace/app-attempt,
asset lease and DNS record receipt, public and operational hosts, EC2 identity and census UUID. It uses
the existing instance-scoped SSM authority; there is no customer API, generic executor or setup fallback.

Both the selected installer bundle and running server must contain this protocol from the **same source
commit**. The bundle's `installer-manifest.json` verifies its actual setup modules and Compose bytes;
the running image's existing `release-manifest.json` and code digest verify runtime content, with separate
exact supervisor/module hashes. A branch name, tag, environment switch or bare commit label grants no support.
Old releases, missing/modified manifests and mismatched releases stay pending. The regular release bundle
and existing updater carry these files. Fresh AWS bootstrap also obtains the bundle for the actual running
image's pinned release and commit, verifies `SHA256SUMS`, runtime hashes and the existing Compose bytes,
then installs only the matching setup modules and manifest. Missing/corrupt/old artifacts leave this optional
capability pending while ordinary app startup proceeds. Earlier compose-only installations need a separately
approved normal bundle update before this command is available. An HQ
installer selected from a source checkout also needs the verified installer bundle, rather than an invented manifest.

From the installed `/opt/tico` directory, the fixed commands are:

```sh
python3 -B -m setup.visual_config capabilities
sudo python3 -B -m setup.visual_config status
sudo python3 -B -m setup.visual_config apply --request "$persisted_request_base64url"
```

Discovery verifies selected source, the running server's generated configuration and shared supervisor,
and the existing census in read-only mode. It does not initialize the backend, allocate census state,
create locks or write data. A successful capability object contains exactly `protocol`,
`installer_revision`, `runtime_revision`, `initial_flags`, `same_instance_apply` and `applied_receipt`.
The booleans describe supported operations; they do not assert current Caddy health or prove application.
An existing stopped or unhealthy Caddy can remain a recovery target. Actual applied-generation, health
and TLS checks are still required before a receipt, and an absent Caddy service remains unsupported.
Runtime verification requires an existing instance; initial-install flags remain pending before that target
can be proved. `apply` accepts only the exact versioned, nonsecret request as unpadded base64url of compact
ASCII JSON (maximum 4096 decoded bytes). It independently reads EC2 IMDSv2 and the persisted census UUID.
Successful output is a challenge-bound asset receipt of at most 2048 bytes. Pending returns exit 2 and a
fixed reason, without a receipt, key, signed address, body, credentials or provider diagnostics.

### Prepare existing local probe material

The operator supplies `/opt/tico/.visual-probe.json`, a regular root-owned file, mode `0600`, at most
4096 bytes, without symlinks. Its exact fields are:

```json
{"install_id":"<the existing census UUID>","token":"<an existing authorized visual token>","sha256":"<64 lowercase hex characters>"}
```

Use an existing visual that an authorized reader can currently open. For a small PNG/JPEG/GIF/WebP
attachment, `sha256` is the SHA256 of its exact served image bytes; HTML and SVG may be transformed and
need the digest of the served response. Obtain the current token from that reader's existing visual `src`,
keeping just the `/visuals/` token component. Prepare this file privately on the installation using a local
editor or private stdin; keep its content out of SSM commands, shell arguments, tickets and logs. Use the
actual census UUID already bound by the trusted Hosting operation. Do not mint a token for another reader,
create a synthetic artifact, generate/export a signing key or loosen file permissions to make a probe pass.

The runtime verifies the existing token with the existing private key and requires at least 30 seconds
of remaining validity. It connects only to that installation's private Caddy service using the exact asset
hostname for SNI/Host and ordinary CA verification. ON requires authorized GET/HEAD, matching served-content
digest, unsigned refusal, app/auth-route refusal and no response cookies. A second signed request carries
inert credential markers. Exact observed renderer bytes, supervisor file digest/generation and health also
prove that the running policy deletes authentication headers and response cookies; the request alone does
not assert stripping. No probe token, key or body leaves the installation.

OFF requires the app-only applied generation, a healthy app front door, and refusal of the **still-valid**
former signed token and app/auth paths on the asset hostname. Its private material fingerprint must match
the preceding successful ON probe. Refresh and verify that existing authorized probe while ON before
requesting OFF; an arbitrary replacement token after OFF cannot manufacture former-read evidence.
An explicit peer TLS name/handshake refusal
can prove retirement with those other barriers; a timeout, invalid certificate or unreachable front door
cannot. Missing, expired or unauthorized material remains pending even after configuration was applied.
For ON, refresh only the private probe file from the existing authorized workflow, then retry the same
persisted operation. An expired former OFF probe remains pending and requires explicit operator recovery;
the command never re-enables serving to obtain evidence. DNS removal, an unsigned 404 and an expired token
do not prove retirement.

### Reconcile and recover

`apply` records intent before changing `.env`, preserving every unrelated byte and refusing ambiguous
multiline/duplicate assignments. Its private `.visual-config.lock` and versioned `.visual-config.json`
serialize operations, preserve their exact tuples and fence stale ON/OFF. Re-enable after OFF requires a
fresh lease on the same app attempt, EC2 instance and census identity. The journal has a one-MiB limit;
it refuses additional intent rather than discard stale-operation tombstones.

A finite local owner holds that lock while recreating only the existing server and Caddy, using fixed
Compose arguments, the installed release and `--pull never --no-build`. Its Docker command budget is
150 seconds; the bounded SSM call may return pending sooner. The operation's process identity, deadline,
stage and any uncertain Docker client identity are visible in `status`. Repeat the **same** request after
the owner settles; do not allocate another operation, lease, server or identity because a response was lost.
If the server restart is durably complete and the Caddy restart has not been dispatched, that same
operation can reach its owed fixed Caddy restart even when Caddy is stopped or its applied marker is
missing. Source/instance/census and journal continuity are checked before the restart; missing applied
health is not proof of success and cannot bypass uncertain dispatch fencing.

After a lost Docker response, that same operation can advance without issuing the mutation again only
when its exact recorded client has exited and a fresh healthy target container proves the expected current
configuration/generation. Unknown dispatch cuts or an unchanged/unhealthy container retain uncertainty.
New revisions cannot overtake it. Use `status` to inspect saved/runtime configuration and applied-generation
observations. A concurrent editor, source update, unrelated environment change or rollback stays pending;
no cached receipt or automatic ON replay repairs it. Resolve the actual install through the existing
operator recovery/update procedure before repeating the same request. If the dispatch identity or target
outcome still cannot be established, retain the journal and seek explicit operator recovery; never delete
the lock/journal, copy another install's receipt or edit uncertainty into success.

## Tico's public demo

Tico runs one public, read-only copy for people who want to look without Docker, unlisted: every answer carries
`X-Robots-Tag: noindex, nofollow` and `robots.txt` disallows everything. It lives on the cell host
([cell mode](../cell.md)) beside the companies and apart from them, set up by `deploy/demo/`:

```sh
deploy/demo/deploy-demo <sha> [--url https://demo.tico.dev] [--image vX.Y.Z] [--tunnel]
```

- The commit (pushed to GitHub) runs as `python -m backend.demo --public-demo`, in the systemd unit
  `tico-demo@blue` or `tico-demo@green`: its own user, the release image's files as its root (the same Python,
  SQLite and screen relay; the deploy refuses an image whose `backend/requirements.txt` or `relay-rs` differ), the
  source read-only, a private `/tmp` for the company, 2 GB, and loopback only (`IPAddressDeny=any`), so it cannot
  reach the network or see the host's companies.
- A deploy builds the idle copy while the other one serves, then stops the old one. The router's `demo` route
  ([Routes](../cell.md#routes)) sends visitors to the first copy that answers, so there is no gap.
- The seed is dated from when the copy starts, so `tico-demo-rotate.timer` builds it again every day at 10:00 UTC.
  `tico-demo-route.timer` puts the route back within 5 minutes if a core without routes rewrote the router.
- On the host: `/srv/tico-demo/tools/current/deploy/demo/tico-demo status`. Sources are in
  `/srv/tico-demo/releases/<sha>`, image roots in `/srv/tico-demo/runtime/<tag>`, settings in `/etc/tico-demo`.
- `--tunnel` puts `demo.tico.dev` (outside the tunnel's `*.tico.team`) into the tunnel's routes; that restarts the
  shared tunnel, so every company drops for a few seconds. Its DNS record is a proxied CNAME to the tunnel.

## Run recovery

Each claim includes `busy_lanes`: the `bot|lane` of every live turn process on that computer
(`main`, or `task:<id>` for a task's own session), and `busy_bots` for bots whose task
worktrees are being maintained. A turn that outlives its lease stays busy until its process exits,
so the server skips new work in that lane on that computer. A server from before lanes refuses
`busy_lanes`; the runner then sends every bot with a live turn in `busy_bots`. The list is kept by the runner supervisor, with no checkout lock files
or durable server fence. Older runners omit the field. When an older server refuses it,
the runner retries the original claim request. No upgrade order is required; both updated
parts are needed for this protection. Separate runner installs sharing a workspace and
harness processes surviving a supervisor crash are outside this protection.

Background row failures appear in Health with their reason; logs repeat a short line at most
hourly for each row, with a traceback on the first failure. A refused due reminder is recorded
once rather than retried on every check. Row-specific SQL errors roll back that row; disk,
I/O, corruption and read-only database failures stop the batch and keep the original error.
