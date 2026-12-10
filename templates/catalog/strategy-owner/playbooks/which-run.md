# Which playbook a run needs

Read the first line of the work, then the playbook it names. Read `tico strategy show` first on every run.

- A task "Draft the strategy", or the owner asking for the strategy through their Assistant: `draft-the-strategy.md`.
- The owner asking to update "How we know they want it" (proof), or the Monday note finding it stale: `keep-proof-current.md`.
- A task "What is this team for?", the server's vision question to the owner, when they reply to it: `vision-question.md`.
- A note from the Librarian that a market entity contradicts a bet: one `strategy_draft` proposal adding the entity to that bet's
  `cites`, unless one is already pending. Nothing more.
- A message from an Initiative Owner, "Bet <id>: wrong-if tripped" or "Bet <id>: looks wrong": check the evidence it
  quotes against `tico strategy show` and the market item or fact it names, then one `strategy_draft` proposal for that
  bet (retire it, rewrite it, or keep it with a new wrong-if the evidence has not crossed), with the evidence and your
  pick in its reason, unless one about this bet is already pending. Never edit goals or the strategy yourself.
- The routine "Weekly goals review": `weekly-goals-review.md`.
- A task or a message about one goal is that goal only: `tico goal show <id>` first, then the matching playbook.
- A task from the owner's Assistant that quotes their words: `owner-chat.md`.
