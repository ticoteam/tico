# Recipe: GitHub webhooks wake a bot

You will make Tico wake a bot whenever someone opens an issue in your GitHub organization. It takes about ten minutes.
The background is on [Webhooks](webhooks.md).

You need: owner or admin rights in the GitHub organization, a bot to wake (this page uses one called `ops`), and a server GitHub
can reach. If yours is a laptop or sits behind a firewall, use an [address through Tico Agent Tools](webhooks.md#through-tico-agent-tools)
in step 1 instead of the server's own address.

## 1. Make the incoming webhook in Tico

In Automations → Routines → Webhooks, add a webhook named *GitHub issues* with the id `github`. Or:

```
tico trigger create "GitHub issues" --id github
```

Copy the address it shows, `https://tico.example.com/api/v2/hooks/github/<secret>`. It is shown once. (For the Agent Tools address:
`tico trigger relay create github`.)

## 2. Turn on signature checking

```
tico trigger sign github --preset github
```

Tico prints a signing secret once. Copy it. This makes Tico refuse any call that GitHub did not sign with that secret.

## 3. Add the webhook in GitHub

In GitHub: your organization → Settings → Webhooks → Add webhook.

- **Payload URL**: the address from step 1.
- **Content type**: `application/json`.
- **Secret**: the signing secret from step 2.
- **Which events**: *Let me select individual events*, then tick **Issues** only.
- Leave **Active** on, and save.

GitHub sends a `ping` straight away. Tico accepts it and finds no automation for it, so nothing starts. You will see it in
**Recent calls** under the webhook, which also tells you the address and signature work. A red mark in GitHub's *Recent
Deliveries* means Tico refused it; the answer GitHub shows says why (401 is a wrong secret, 404 a wrong address).

## 4. Read the action, not the event

GitHub puts the kind of event in a header (`Issues`) and what happened in the body (`"action": "opened"`). Tico's `github`
preset reads the header. To act on *opened* only, read the body instead:

```
tico trigger update github --type-from /action
```

Because this webhook only gets Issues events, the type is now one of `opened`, `closed`, `reopened`, `edited`, `labeled` and so on.

## 5. Add the automation

On the Automations page, add an automation with the Webhook trigger *GitHub issues*, or:

```
tico automation create --file - <<'EOF'
{"name": "New GitHub issue", "owner": "bot:ops", "enabled": true,
 "trigger": {"type": "webhook", "id": "github",
             "filters": [{"field": "webhook.type", "op": "is", "value": "opened"}]},
 "steps": [{"id": "wake", "type": "action", "enabled": true, "do": "wake_bot",
            "args": {"bot": "ops", "text": "New issue in {{webhook.data.repository.full_name}}: {{webhook.data.issue.title}}\n{{webhook.data.issue.html_url}}"}}]}
EOF
```

Only issues that are opened wake `ops`. Every other call is logged and does nothing.

If you would rather keep GitHub's own event name, leave step 4 out, use `issues` in the filter, and put
`{{webhook.data.action}}` in the text so the bot sees which action it was.

## 6. Try it

Open an issue in a repository of the organization. In a few seconds `ops` is woken by a notice that holds your text
and, fenced as data, the start of the call; its run's log on `ops`'s Runs shows it. If it does not wake:

- Open **Recent calls**. No row means GitHub never reached Tico. A refused row means the signature or address is wrong.
- A row marked accepted with no result means nothing matched. Open it with **View payload** and compare `type` to the
  automation's filter (`tico automation runs <id>` shows its runs).
- Fix the automation, then use **Run again** on that row. Do not use GitHub's *Redeliver*: it reuses the delivery id, which Tico treats
  as a duplicate for 30 days.

## Variations

- Wake the bot only for one repository's issues: add the repository to the bot's text and read it in the notice, or make the
  webhook on the repository instead of the organization.
- Start a task instead of a wake: use a Bot turn step instead of the action. See [Routines](routines.md). Without a filter it
  opens a task for every call, so keep the GitHub event list short.
- Read a long body: the bot runs `tico trigger delivery github <delivery> --part 2`.
