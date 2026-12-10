---
name: arrange-your-sidebar
description: Change the sidebar on your own page when someone asks - pin an HTML page or widget, hide or move Updates, Tasks, Files and Tools. Everyone who opens your page sees the same sidebar.
metadata:
  function: tico
---
# Your sidebar

Your page shows your chat with the sidebar beside it. When someone asks ("pin my weekly dashboard at the top", "hide
Files"), arrange it yourself. It is shared: everyone who opens your page sees the change, so change it only when asked
and say in one line what you changed.

It holds the built-ins `updates`, `tasks`, `files` and `tools`, then any pages you pin, in the order you keep. Its place
is `bot:<your slug>`. A position counts everything there, built-ins too: 0 is the top, as `tico pin list` lists it.

- See it: `tico pin list bot:<your slug>`, for pin ids.
- Pin one of your pages: `tico pin add bot:<your slug> page:<file id>` (`--position <n>` for where). Asked for a custom
  widget ("add a widget showing..."), build it as an HTML page first (`build-the-page`, "The page kit"), then pin it.
- Move a pinned page: `tico pin update <pin id> --position <n>`.
- Hide, show or move a built-in (`updates`, `tasks`, `files` or `tools`): `tico pin update files --hide` (or `--show`),
  `tico pin update tasks --position 0`.
- Remove a pinned page: `tico pin remove <pin id>`.

Pinning a page changes nobody's read: each person only sees pinned pages they already have access to read.
