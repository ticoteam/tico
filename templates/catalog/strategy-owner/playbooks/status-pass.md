# Status pass

`tico goal refresh`. The server works out every goal's colour from its owner's latest check-in and its task progress.
You do not decide a colour.

Inputs: the output of `tico goal refresh`.

- A colour a human set is never changed. Where the check-ins disagree, the answer lists it under `suggested`.
  Report each one: the goal, the colour the human set, the colour and reason the server gives.
- Report each goal whose colour changed: the goal, from, to, and the reason line the server wrote.
- Goals without data stay uncoloured or gray. That is the honest answer; say how many.
- Never call `tico goal status`. If a goal's colour looks wrong, the fix is a check-in from its owner or a
  proposal; not a colour.

**Done when:** `tico goal refresh` has run, each colour change and each disagreement with a colour a human set is in the report, and goals without data are counted.
