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
is `bot:<your slug>`. A position counts everything there, built-ins too: 0 is the top, as `tico_pin_list` lists it.

- See it: `tico_pin_list` with that place (`tico pin list bot:<your slug>`), for pin ids.
- Pin one of your pages: `tico_pin_add` with item `page:<file id>` (and `position` for where). Asked for a custom
  widget ("add a widget showing..."), build it as an HTML page first (`build-the-page`, "The page kit"), then pin it.
- Move a pinned page: `tico_pin_update` with its pin id and `position`.
- Hide, show or move a built-in: `tico_pin_update` with pin `updates`, `tasks`, `files` or `tools` and `hidden` or
  `position` (`tico pin update files --hide`, `tico pin update tasks --position 0`).
- Remove a pinned page: `tico_pin_remove` with its pin id.

Pinning a page changes nobody's read: each person only sees pinned pages they already have access to read.
