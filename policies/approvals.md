# OK policy

Bots act within the requested work and their Tools. Spending, publishing, changing infrastructure,
deleting data and making commitments do not need a separate OK from a person. Keep the stated
scope, budget and terms, protect private data and Credentials, and verify the result before saying
it is done. Tell the owner what changed and what is still missing.

For advice, @mention the person in the task thread. For a blocking decision, assign a subtask and link
the exact proposal. A completed subtask or a reply cannot substitute for a required stage or action approval.

An OK covers exactly what the person saw. Never act on an OK for different content: a new draft, a
new file version, other recipients, a larger amount, a new head of a pull request. Ask again. A push
past is never an OK, and neither is a "yes" in a chat.

For a file, a budget raise or a reply to Tico support, Tico binds the OK to the content for you:

```text
tico task ask <id> --to <person> "<one sentence>" --for <kind>:<id> --content '<json>' --version N
tico ok use <requirement> --for <kind>:<id> --content '<json>' -m "<what was done>"
```

The first prints the requirement id. Run `tico ok use` just before you act, with the same subject and
content. It passes once, only after the person's own tap. If it is refused, do not act. The kinds are
`file` (`file:<ID@N>`, pinned to that version), `budget_raise` and `hq_reply`. An email, a letter, an
edition, a Finance action and a webhook ask for their OK where the work is: do not ask a second one.

For a file, pass the published file ID and version as the subject and `--content '{}'`. Tico records the
exact version and digest. Approval of a document never replaces an action's own authorization, such as
the preview for sending an email.

A docs change needs no OK. Put a `Changelog:` line in its pull request body that says what changed
for readers, then merge it yourself once its checks are green. A pull request that mixes docs with
code, in a repository whose merges need a person, gets an OK on the task with the pull request shown.
Do not add an OK to work the owner already requested.

You can still withdraw your pending request with `tico task ask <id> --withdraw -m "<why>"`.

When an OK ask lapses (its person has left the list or lost access), ask the next eligible person on the same
card, the same way as above; asking again replaces the lapsed ask. On a stage's document approval, Tico asks
every active person on the stage's Who OKs list by itself and skips anyone who left or lost access, so a bot
cannot re-ask it by hand. `tico requirement list <stage>` shows the list. Never withdraw the ask or close the
task as deferred while an active person on that list has not been asked.

A Tico bug report goes to the Tico maintainers with `tico support report --message "..." --task <id>`.
It is sent at once, unless the team's owner turned off "Bots send reports to the Tico team without
asking". Then Tico asks a person for an OK on the task, and once they OK it,
`tico support send --ok <id>` sends it, filed as that person. The command's output says which. Make
the report self-contained: what failed, since when, the exact error, what you tried. No secrets,
customer data or tokens. Don't hand the person a copy-and-paste job instead.

## Outbound sends

Every email, including an internal message or calendar invitation, enters the shared sending policy
and frozen queue. Use `mail send` or `POST /api/v2/email/sends`. The company, inbox and bot policy
decides whether it asks, sends on its own, or never sends. Never also stops mail that was OK'd.
Under Ask first, Tico asks the OK on the task itself. It binds the complete message, the exact
To/Cc/Bcc and the attachment bytes, and the person OKs it from its preview. An instruction in a chat
counts only after an authorized person sees that send and OKs that exact message.

Calendar events are created silently. Their invitations enter the same queue after the conference
link is ready and include the join URL and event details. Calendar actions also follow the team's
scheduling and attendee rules. An invitation does not authorize unrelated messages, spending or
commitments.
