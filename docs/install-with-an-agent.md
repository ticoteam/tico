# Install Tico with an agent

You are an AI agent, and someone asked you to install Tico on their own computer or server. Everything here runs from a
shell. Tico is free and open source (Apache-2.0): there is no Tico account, credit card or domain to set up.

If they want Tico to host it for them instead, follow [tico.dev/agent.md](https://tico.dev/agent.md). If their Tico is
already running and you only need to work in it, see [Connect an external agent](connect-an-agent.md).

## Ask first

1. **Which computer?** A Mac with Docker Desktop running, or Linux (x86_64 or arm64) with `sudo`. 2 GB of memory and
   20 GB of disk run a first agent; see [Sizing](sizing.md).
2. **Their email**, for the owner's sign-in. It stays on their server.
3. **What pays for the models?** Their Claude, ChatGPT or Gemini plan, or an Anthropic or OpenAI API key.
4. **Who will use it?** Only them: continue here. Other people too: do the [team install](#install-it-for-a-team).

Tell them the installer adds Docker on Linux if it is missing. Never print, commit or send on the owner link, the owner
token or a model key.

## 1. Install

```sh
umask 077
mkdir -p ~/tico-install && cd ~/tico-install
curl -fsSL https://tico.dev/install.sh -o install.sh
sh install.sh --local --owner-email you@example.com < /dev/null > install.log 2>&1; echo "exit $?"
```

`~/tico-install` is your private work folder; run everything on this page from it. The install takes two to five minutes.
Add `--offline` to turn off Tico Support, the install count and update checks. The log has the owner's sign-in link near
its end, so keep it private. Running the same line again is safe: it repairs and keeps the settings.

| Exit | Meaning |
|---|---|
| 0 | installed and healthy |
| 2 | wrong option |
| 3 | this computer does not qualify; the log says why |
| 4 | download or checksum failed |
| 5 | Docker or Python could not be set up. On a Mac, start Docker Desktop |
| 6 | setup or the health check failed |

Check it:

```sh
curl -fsS http://127.0.0.1:8765/healthz
```

`"ok":true` means the server is up, and `release` is its version.

## 2. Let yourself in

Tico is in `/opt/tico` (`~/tico` on a Mac, where you leave out `sudo`). This keeps the owner's token in a private file and
makes a small script that calls [Tico's MCP tools](connect-an-agent.md#the-server):

```sh
umask 077; cd ~/tico-install
(cd /opt/tico && sudo docker compose exec -T server cat /data/local-owner.token < /dev/null) |
  sed 's/^/Authorization: Bearer /' > owner.txt

cat > call.sh <<'EOF'
# sh call.sh TOOL ['{"json":"arguments"}']
args=${2:-'{}'}
curl -sS -w '\n' http://127.0.0.1:8765/api/v2/mcp -H @owner.txt -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"'"$1"'","arguments":'"$args"'}}'
EOF

sh call.sh tico_whoami
```

The answer is JSON-RPC: what the tool returned is in `result.content[0].text`. For every tool and its arguments, send
`{"jsonrpc":"2.0","id":1,"method":"tools/list"}` to the same address.

## 3. Connect a model

**A plan (Claude, ChatGPT or Gemini):** the person does this part. Give them the sign-in link from the log and ask them to
press **Connect** in the setup chat that opens. If Tico is on a server, they first run this on their own computer and leave
it open:

```sh
ssh -N -L 8765:127.0.0.1:8765 user@server
```

**An API key:** ask them to save it in a file themselves, such as `~/tico-install/model-key`, so it never enters your
chat. Then (`openai_key` for OpenAI):

```sh
cd ~/tico-install
printf '{"kind":"anthropic_key","owner_id":"","name":"Company key","secret":"%s"}' "$(tr -d '\n' < model-key)" |
  curl -sS http://127.0.0.1:8765/api/v2/model-subscriptions -H @owner.txt -H 'Content-Type: application/json' \
    -H "Idempotency-Key: model-key-$(date +%s)" -d @-
```

The answer has the key's `id`, and never the key. Saving does not test the key: a wrong one shows up at the first run.

Then look at who pays for the Assistant:

```sh
sh call.sh tico_subscription_show '{"bot":"assistant"}'
```

An empty `"subscriptions":{}` means nothing does yet (a new server up to v0.6.585 never fills it in). Set it for the two
built-in agents that do the setup work, with the key's `id` (`codex` for an OpenAI key; for a plan, `"kind":"pool"` and
the person as `target`):

```sh
for bot in assistant agent-ops; do
  sh call.sh tico_subscription_set '{"bot":"'$bot'","runtime":"claude","kind":"key","target":"<key id>"}'
done
```

## 4. Finish setup and prove it works

```sh
cd ~/tico-install
sh call.sh tico_setup_complete | tail -c 60   # ends with "needed":false and "isError":false
sh call.sh tico_assistant_send '{"text":"Reply with one short sentence so I know you are working."}'
sleep 60
sh call.sh tico_run_list '{"bot":"assistant"}'
sh call.sh tico_assistant_read
```

**It works when the Assistant's reply is in `tico_assistant_read`.** Don't tell the person it is ready before that. The
first run also installs the model's CLI, so give it a few minutes. If there is no reply:

| What you see | What to do |
|---|---|
| no run, and `tico_health_check` says a login is required | nothing pays for the Assistant yet: do the last part of step 3 |
| a run failed with `Invalid API key` or `Incorrect API key`, or `tico_health_check` says the key was refused or shows its `next reset` | the provider refused the key or it is out of credit. Ask for credit, or for a new key in `model-key`; then run step 3's key command again with `/<key id>` added to its address. That replaces the key, and the Assistant tries again by itself |
| `tico_health_check` says no computer is online | wait a minute, then read `sudo docker logs tico-runner` |
| anything else | `tico_health_check` lists what is wrong, most urgent first, with fixes. Don't retry in a loop |

## 5. Hand it over

```sh
rm -f ~/tico-install/owner.txt ~/tico-install/model-key
```

Do this even if step 4 failed and you are stopping; step 2 makes `owner.txt` again.

Tell the person:

- the address, `http://127.0.0.1:8765` (through the `ssh` line above if it is on a server), and where the sign-in link is:
  `~/tico-install/install.log`. Anyone who has the link and can reach the computer can sign in as them;
- what you tested and what you did not;
- [backups](install.md#backups-and-restore) stay on the same computer until they set a bucket;
- **Update now** in Settings [installs new releases](updates.md);
- the next step: ask the Assistant for the first agent, or follow [Your first result](install.md#your-first-result).

To keep working in their Tico, ask them for a token from **Settings > Account > API tokens** and connect as
[Connect an external agent](connect-an-agent.md#each-agent) says.

## Install it for a team

Other people need a real address and sign-in, so never open port 8765 to the internet. The person needs a domain pointing at
the server and a Google or Microsoft OAuth client whose redirect address is `https://<domain>/auth/callback`; the server needs
ports 80 and 443. With those, this asks nothing:

```sh
TICO_OIDC_CLIENT_SECRET=... sh install.sh --yes -- --domain tico.example.com --front-door caddy \
  --server-ip 203.0.113.7 --auth google --client-id 1234-abc.apps.googleusercontent.com \
  --company Acme --owner-email you@example.com --backup local
```

[Install the server for your team](install.md#install-the-server-for-your-team) has the other choices, such as Cloudflare Tunnel.
For a small private team, [Tailscale](install.md#private-team-access-with-tailscale) needs no public address. A team install
has no owner token: the owner signs in at the address and gives you a token as above.

## Add another computer

Agents run on any computer you join. With `owner.txt` from step 2, make a one-time code (it lasts 15 minutes):

```sh
cd ~/tico-install
curl -sS -X POST http://127.0.0.1:8765/api/v2/enrollments -H @owner.txt -H 'Content-Type: application/json' \
  -H "Idempotency-Key: computer-$(date +%s)" -d '{}'
```

Then run the line for that kind of computer from [Add computers](install.md#add-computers-to-run-your-bots).
