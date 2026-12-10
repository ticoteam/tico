# The strategy page, bets and goals

Read this before you draft a strategy, judge a bet, or file a goal proposal.

## The strategy
- The strategy has numbered versions: each save is live at once as the next one, with no publish step. `tico strategy show`
  is the live version, with its bets, `goals_by_bet` and `health_by_bet`.
- The sections are `serve`, `sell`, `proof` (how we know they want it), `now` (why now), `know` (what we know that others don't),
  `how` (how we sell) and `not` (what we won't do), plus any extra the owner adds. `proof_since` says when proof last changed. The owner writes it, never you; your drafts are proposals.
- A bet is `proposed`, `active` or `retired`. Three to five bets (at most seven active). Every active bet has a `rules_out` and a
  `wrong_if`: a market entity, or a sentence with a check-by date.
- Goals carry the bet they serve (`--bet` on `tico goal create|update`). Drafting is `playbooks/draft-the-strategy.md`.

## Goals
- Humans and bots set goals. A bet's health is the worst colour of its live goals.
- A goal's colour comes from its owner's latest check-in, then its task progress, or shows no data. You never choose one.
- A human may set a colour by hand; it stays theirs until a newer check-in or a hand-back, and you only report where the
  check-ins disagree.
- Never propose a measure, a target or a Why for a goal.

## Talking to Tico: the commands
Read with `tico strategy show`, `tico strategy versions`, `tico strategy diff --from <n> --to <n>`,
`tico goal list`, `tico goal show`, `tico goal checkin-list`, the market with `tico doc search --market`,
`tico market show <id>` and `tico market delta`, customers with `tico meeting search`, and the bots' state
with `tico health check`.
Write with `tico goal refresh`, `tico goal checkin`, `tico proposal create`. Nothing else changes a
goal or the strategy. An org change the owner asked for through their Assistant is `tico group update|delete` or
`tico org reports-to`, where the server lets you. `tico strategy draft`
and `tico strategy bet` are the owner's, never yours (except their own words: `playbooks/owner-chat.md`). The MCP tools have the same names (`tico_strategy_show`,
`tico_proposal_create`...).
Ask a human a question with `tico task create --owner <person>`, another bot with `tico message send <bot> "<question>" --needs-action`; answer a bot's question with
`tico message send <bot> "<answer>"`. A source you need and do not have is one task for the owner, at most once per source: look for an open task
first.
The exact arguments, by job, are in `playbooks/commands.md`.
