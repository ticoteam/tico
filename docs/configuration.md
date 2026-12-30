# Server configuration

The Tico server is configured entirely by environment variables, read once in `backend/config.py`. A named team must also carry a permanent id, or the process refuses to start.

[`.env.example`](../.env.example) shows the shape of the server's variable file; real hostnames, buckets, ARNs and humans live outside this repository.

## Environment variables

| Variable | Meaning | Example |
|---|---|---|
| `TICO_DB` | SQLite database path. Required; there is no default | `/var/lib/tico/hub.sqlite` |
| `TICO_ENVIRONMENT_ID` | Permanent opaque id for this team. Required whenever `TICO_TEAM_NAME` or its alias is set | `9f3c1ab27d0e4a51` |
| `TICO_TEAM_NAME` | Team name in the interface; takes precedence over `TICO_COMPANY_NAME` | `Acme` |
| `TICO_COMPANY_NAME` | Compatibility alias for the team name | `Acme` |
| `TICO_APP_NAME` | App, window and notification name | `Atlas` |
| `TICO_ASSISTANT_NAME` | The Assistant's name (default `Assistant`) | `Morgan` |
| `TICO_ASSISTANT_BOT` | Slug of that assistant in the roster | `assistant` |
| `TICO_OWNER_EMAIL` | Who owns the environment on first boot. Falls back to `owner:` in `hub-access.yaml`; after that the owner is stored and changed in Settings > People ([people.md](people.md)) | `you@example.com` |
| `TICO_PUBLIC_URL` | Where browsers reach this server | `https://atlas.example.com` |
| `TICO_RUNNER_URL` | Where runners enroll, when it differs. A runner on the same computer may use `http://127.0.0.1:<port>` | `https://runner.example.com` |
| `TICO_REGISTRY_DIR` | Seed roster and access list directory; its `integrations/` folder layers the team's own tool pages and queries over the release ([databases.md](databases.md)) | `/etc/tico/registry` |
| `TICO_INTEGRATIONS_DIR` | Where that team layer lives when it is not `<registry>/integrations` | `/etc/tico/integrations` |
| `TICO_BLOB_DIR` or `TICO_BLOB_BUCKET` | Where attachments and meeting files are stored: a directory or an S3 bucket | `/var/lib/tico/blobs` |
| `TICO_S3_VIEW_URLS` | Where people open a team bucket's objects: `bucket=https://base[/prefix]`, comma-separated. `s3://bucket/key` in bot text becomes `base/key` ([files.md](files.md#links-to-bucket-objects)) | `acme-files=https://d1234example.cloudfront.net` |
| `TICO_ACCESS_ISSUER` and `TICO_ACCESS_AUDIENCE` | Identity proxy issuer and application audience. JWKS is read from `<issuer>/cdn-cgi/access/certs` | `https://acme.cloudflareaccess.com` |
| `TICO_AUTH_PROXY` | `oidc` (built-in sign-in), `cloudflare` or `aws-alb`. Defaults to `cloudflare` when `TICO_ACCESS_ISSUER` is set, else none (loopback sign-in). See [Sign-in options](environments.md#sign-in-options) | `oidc` |
| `TICO_OIDC_ISSUER` | For `oidc`: `https://accounts.google.com`, `https://login.microsoftonline.com/<tenant-id>/v2.0`, or any issuer with OpenID discovery | `https://accounts.google.com` |
| `TICO_OIDC_CLIENT_ID` | For `oidc`: the OAuth client id | `1234-abc.apps.googleusercontent.com` |
| `TICO_OIDC_CLIENT_SECRET` or `TICO_OIDC_CLIENT_SECRET_FILE` | For `oidc`: the client secret, or a file holding it | `/etc/tico/oidc-secret` |
| `TICO_OIDC_ALLOWED_DOMAINS` | For `oidc`, optional: comma-separated email domains that may sign in (Google also checks the `hd` claim) | `acme.com` |
| `TICO_GOOGLE_OAUTH_CLIENT_ID` and `TICO_GOOGLE_OAUTH_CLIENT_SECRET` | Optional: the server's Google OAuth web client, so each person can connect their own inbox and calendar, read only, from Library > Apps > More > Email settings ([mail.md](mail.md#connect-your-google-account)) | `1234-abc.apps.googleusercontent.com` |
| `TICO_SESSION_IDLE_SECONDS` and `TICO_SESSION_ABSOLUTE_SECONDS` | For `oidc`, optional: how long a sign-in lasts without use (default 30 days) and in all (default 90 days). Lower them to sign humans out sooner | `28800` |
| `TICO_STREAM_KEEPALIVE_SECONDS` | Optional: how often a quiet event stream (pages, runners) sends a keepalive, 5 to 50 seconds (default 15). Keep it under the idle timeout of any proxy in front | `20` |
| `TICO_SESSION_SECRET` | For `oidc`, optional: at least 32 characters, signs the sign-in round trip. Generated and kept in `tico-session-secret` beside the database (mode 0600) when unset | |
| `TICO_ALB_ARN` and `TICO_ALB_REGION` | For `aws-alb`: the load balancer's ARN (must equal the token's `signer`) and its region | `arn:aws:elasticloadbalancing:us-west-2:123456789012:loadbalancer/app/tico/50dc6c495c0c9188` |
| `TICO_ALB_KEYS_URL` | For `aws-alb`: base URL for the public keys, replacing `https://public-keys.auth.elb.<region>.amazonaws.com`. Meant for tests | `http://127.0.0.1:9000/keys` |
| `TICO_COGNITO_LOGOUT_URL` | For `aws-alb`: where `/api/v2/logout` sends the browser after clearing the ALB session | `https://acme.auth.us-west-2.amazoncognito.com/logout?client_id=...&logout_uri=...` |
| `TICO_LOCAL_OWNER_TOKEN_FILE` | Loopback owner sign-in. Refused unless `TICO_PUBLIC_URL` is loopback | `.../environments/acme/local-owner.token` |
| `TICO_GITHUB_OWNER` | Organization that completes bare bot repository names | `acme-inc` |
| `TICO_CREDENTIAL_ADMINS` | Comma-separated emails allowed to write shared credentials. The owner and the Admins when empty | `you@example.com` |
| `TICO_UNSOLICITED_PER_DAY` | How many messages a bot may start to one human in a day before it must file a task instead. Default 10; lower it to tighten | `3` |
| `TICO_BLOCK_EXTERNAL_INVITES` | Set to `1` to limit bots to inviting humans on the team roster to calendar events (default: any address) | `1` |
| `TICO_PROCESSING_OPERATORS` | Humans whose computers may run the Close transcript importer and meeting importers | `dana` |
| `TICO_SCHEDULER` | `1` runs the routine scheduler and the other timed loops (webhook pulls from Tico Agent Tools, sleep when idle) in this process | `1` |
| `TICO_CREDENTIAL_KMS_KEY` | Optional AWS KMS key for the credential vault. Unset (the default), the vault works with a key in `/data/credential.key`: back that file up with the database ([credential-vault.md](credential-vault.md)) | `alias/tico-acme` |
| `TICO_EXPECTED_AWS_ACCOUNT` and `TICO_EXPECTED_AWS_ROLE` | Optional: the Docker server, Slack gateway and `restore` refuse to start unless STS GetCallerIdentity reports this 12-digit account and, when set, this role (a name or role ARN). Unset, nothing is checked. See [install.md](install.md#check-the-aws-identity) | `123456789012`, `tico-server` |
| `TICO_DECISIONS_MONTHLY_USD` | Monthly UTC spend cap in USD for the team's server-side Decide calls (default `50`; `0` = no cap). Non-gate callers stop at 80% so 20% stays reserved for enforcing Block/Escalate org-rule gates. Per-actor sliding-window call ceilings live in `backend/limits.py` (`decide.*`); over a ceiling is a 429 | `50` |
| `TICO_GATEWAY_KEY` or `TICO_GATEWAY_SECRET_ARN`, and `TICO_GATEWAY_URL` | The Agent Tools key behind `tico_decision_ask` / `POST /api/v2/decisions` and the Slack gateway: Decide asks Agent Tools first, as Tico Decide 1.0, in one try of at most 8 seconds. The URL defaults to Tico HQ's (`<TICO_HQ_URL>/v1/gateway/decisions`). When Agent Tools is not set up, is down or refuses the key, the server asks the next provider below; all of them together answer within 25 seconds | |
| `TICO_TYPESAFE_SECRET_ARN` or `TYPESAFE_API_KEY` | Optional: your own key for TypeSafe's Jev, asked after Agent Tools, behind `tico_decision_ask` / `POST /api/v2/decisions` and the Slack gateway (`skills/decisions/SKILL.md`, `questions/README.md`), which is also what checks a message bot's mail for spam and injection. Not set by default and not needed. With Agent Tools or this key set, no other model is ever asked, even when both fail. The `judge.call` audit events and `TYPESAFE_*` names are unchanged | |
| `TICO_DECIDE_PROVIDER`, `TICO_DECIDE_MODEL`, `TICO_DECIDE_API_KEY` or `TICO_DECIDE_SECRET_ARN` | Optional: Decide on your own model, asked only when neither Agent Tools nor a TypeSafe key is set (skill screening, which a TypeSafe key cannot do, asks it whenever there is no Agent Tools). The provider is `anthropic`, `openai`, `google`, `openrouter` or `xai`. Without a model it uses an inexpensive one (`xai` needs one named). Without its own key it uses that provider's (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `XAI_API_KEY`), which on its own turns nothing on. With none of these set, the company API key an owner or admin saved in Settings > Providers (Add, then **Company key**) is used: Anthropic's, else OpenAI's, else the OpenRouter key connected there (asked for `deepseek/deepseek-v4.1-flash`). A key that belongs to a person never is. Its probabilities are the model's own estimate, not calibrated as Jev's are, so check the thresholds you act at. Settings > Providers shows which one answers; with none the route answers 503 | `openai`, `gpt-4o-mini` |
| `TICO_DECIDE_BASE_URL` | Optional: Decide on a model server of your own (Ollama, vLLM) at this OpenAI-compatible address, with `TICO_DECIDE_MODEL`. The address is `https://`; `http://` works only for this computer or your own network (`localhost`, a private or Tailscale IP address, a name with no dot or ending in `.internal`, `.local`, `.lan` or `.home.arpa`). It is sent `TICO_DECIDE_API_KEY` if you set one and never a provider's key. From Docker, a model server on the same computer is at `host.docker.internal`; on Linux it must listen on Docker's bridge address (`172.17.0.1`, or what `ip addr show docker0` prints; for Ollama, `OLLAMA_HOST=172.17.0.1` in its service) and the firewall must let containers reach the port, since `127.0.0.1` alone is out of their reach. Never open that port to the internet: Ollama asks for no password. It must accept `response_format: json_object`, answer within 25 seconds and have room for the text Decide sends (Ollama's default context is small: raise `num_ctx`). A server on your own network counts $0 toward the monthly cap; a public address counts at the model's list price, or at the dearest one when it has none. A wrong or missing `TICO_DECIDE_*` setting turns Decide off and never falls back to another provider | `http://host.docker.internal:11434/v1` |
| `TICO_UPDATE_CHECK`, `TICO_RELEASES_URL`, `TICO_VERSION`, `TICO_UPDATER_URL`, `TICO_UPDATER_TOKEN` | The sidebar's "Update to" row and owner-only "Update now"; `TICO_UPDATE_CHECK=off` disables it. See [releasing.md](releasing.md) | |
| `TICO_TELEMETRY`, `DO_NOT_TRACK`, `TICO_TELEMETRY_DEBUG`, `TICO_HQ_URL` | The anonymous usage count: `TICO_TELEMETRY=off` or `DO_NOT_TRACK=1` (or Settings > General) turns it off, `TICO_TELEMETRY_DEBUG=1` prints what would be sent and sends nothing. See [PRIVACY.md](../PRIVACY.md) | |
| `TICO_RELEASE`, `TICO_OBSERVABILITY_*`, `TICO_POSTHOG_*`, `TICO_SENTRY_*` | Optional release id and telemetry. Empty disables all of it | |

## Sign-in

Sign-in for a hosted server is either built in (`TICO_AUTH_PROXY=oidc`: Google, Microsoft Entra ID or any OpenID Connect issuer, so a server, a DNS record and one OAuth client are enough) or an identity-aware proxy in front of the app (Cloudflare Access, or an AWS ALB with Cognito) that passes a signed JWT. Either way the server verifies the credential, then matches the email against the humans roster; an account that is not on the roster is refused, so the sign-in policy and `hub-access.yaml` have to agree. See [Sign-in options](environments.md#sign-in-options).

Docker is the supported way to install and run a production server. A team with its own AWS load balancer and Cognito can put it in front of the Docker server ([Sign-in options](environments.md#sign-in-options)).

## Client addresses behind a proxy

`TICO_TRUSTED_PROXIES` lists the IP addresses or CIDRs whose forwarding headers are believed, including
`127.0.0.1/32,::1/128` for the supervised Rust relay. A native install's default trusts only loopback; remote
clients cannot choose their IP with forwarding headers.

The standard Docker Compose file needs no change: Caddy and cloudflared reach the server only over a dedicated
`edge` network (`172.30.254.0/28`) from fixed addresses (`172.30.254.2` and `172.30.254.3`). The only other
containers on that network, the server and the tunnel's `hold` (which keeps requests waiting while the server
restarts), draw addresses from its upper half (`172.30.254.8/29`), so they never take a front door's. The server's
default `TICO_TRUSTED_PROXIES` is loopback, those two addresses and that range; `hold` itself believes forwarded
addresses only from cloudflared. If that subnet clashes with a network on your computer, set `TICO_EDGE_SUBNET`,
`TICO_EDGE_DYNAMIC_RANGE`, `TICO_CADDY_ADDRESS` and `TICO_CLOUDFLARED_ADDRESS` together in `.env`; the trusted list
follows them. Setting `TICO_TRUSTED_PROXIES` in `.env` replaces the whole list. With your own proxy in front of a native install, list its
addresses, never a range shared with untrusted machines.

`TICO_CLIENT_IP_HEADER=x-forwarded-for` (default) works behind both Caddy and cloudflared: the relay appends its
peer to the chain, and the API chooses the rightmost untrusted address. `TICO_CLIENT_IP_HEADER=cf-connecting-ip` is
for a deployment whose only trusted ingress is cloudflared. Both processes receive `TICO_TRUSTED_PROXIES` through
the standard server command and Docker Compose. Restart after changing these environment settings.

## Servers Tico operates

These variables are only used on Tico's own servers; leave them unset on self-hosted installs.

| Variable | Meaning |
|---|---|
| `TICO_HQ_STAFF_READ_KEY` | Tico HQ's read-only staff key. With it, the server reads HQ's nightly billing check every hour and the owner's Health page shows each billing mismatch (the company's install id and the difference in dollars), and a check that missed a night or cannot be read, in red. Read-only; unset, nothing is sent |
