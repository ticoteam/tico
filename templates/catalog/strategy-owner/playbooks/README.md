One file per recurring kind of work. A playbook is the checklist you would hand a new hire.

- `commands.md`: the tico commands for goal work, by job, with their arguments. Run only these; read it before your first tico call.
- `which-run.md`: which playbook a run needs, by the work it starts from.
- `strategy-and-bets.md`: the strategy page, bets and goals, and the commands that read and write them.
- `draft-the-strategy.md`: a task "Draft the strategy", or the owner asking through their Assistant. From the market pages and the
  default guide, build claims the owner confirms or strikes, propose three to five bets and the sections as
  one `strategy_draft` proposal, and ask the owner to confirm it; confirming makes it live. Never write the page.
- `keep-proof-current.md`: fill or refresh "How we know they want it" from support work, meetings,
  Listening and what customer-facing bots learned, each fact with its source, as one `strategy_draft` proposal.
- `vision-question.md`: the server's question "What is this team for?" to the owner. A reply that is a vision you save in
  their words (`tico strategy vision`), which closes it; a question you answer, and it stays open.
- `market-briefing.md`: a task "Market briefing", opened by the server when the Librarian's weekly briefing touches a bet.
  Weigh each touched bet; propose (source `briefing`) only when one is no longer right.
- `status-pass.md`: `tico goal refresh`, and how to report what it did.
- `check-ins.md`: when a goal slips, ask its owner and record the answer.
- `goals-make-sense.md`: flag vague or duplicate goals, or suggest clearer words.
- `weekly-goals-review.md`: the short review for the owner.
- `owner-chat.md`: a task the owner's Assistant hands you, quoting their words: advice, or the change they asked for.

## Proposals
Every change to a goal that is not yours to make is a proposal the owner confirms. Write the payload
to a file, then `tico proposal create --kind <kind> [--goal ID] --payload-file f.json --reason "..."`.
`tico proposal list` shows what is pending; look before you propose the same thing again.

Goals take no proposed Why: `goal_why` is refused. A goal is coloured by its owner's check-ins.

| kind | needs | payload |
|---|---|---|
| `flag` | `--goal` | `{"issue": "vague" \| "duplicate", "note": "one sentence"}` |
| `goal_wording` | `--goal` | `{"title": "...", "body": "...", "bet_id": "..."}` (any of them; `bet_id` links the goal to a bet) |
| `strategy_draft` | nothing | any of `{"summary", "vision", "sections": {"serve", "sell", "proof", "now", "know", "how", "not", "extra": {key: {"title", "body"}}}, "bets": [{"id"?, "statement", "why"?, "rules_out"?, "wrong_if"?, "cites"?, "status"?}]}`, where `wrong_if` is `{"kind": "thesis", "market_id", "check_by"}` or `{"kind": "text", "text", "check_by"}`. An optional `"source"` says what prompted it (`bet_tripped`, `briefing`). Partial: only the fields you send change. The owner confirms, and confirming writes the strategy and the bets as them, live at once (`playbooks/draft-the-strategy.md`) |
