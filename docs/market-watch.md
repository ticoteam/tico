# Market watch

Market watch reads the pages of the organizations on your [market map](strategy.md) and tells the Librarian when one
changes. It is for the pages where a change is news: pricing, changelog, careers, docs and the home page.

[Strategy](strategy.md) · [Librarian](librarian.md) · [Weekly briefing](market-briefing.md) · [System routines](system-routines.md)

## What it does

- Once a day the server reads each watched page. No model is called.
- The first read is a baseline and files nothing.
- A later read that differs from the baseline by at least 40 characters files three things: a piece of evidence (source kind
  `page-change`, the added and removed lines as its quote), a market insight for the Librarian to curate, and an event on
  the entity. The baseline moves only when a change is filed, so small edits add up.
- A change alone is not a market fact: it may be layout or wording. It reaches the entity only when the Librarian applies
  the insight ([Strategy](strategy.md#the-fit-check)); a rejected insight changes nothing.
- Lines that are only numbers, dates or a copyright notice are ignored, so a changing year files nothing.
- The server uses the same limits as `tico doc fetch`. It checks every hop for a public address, follows up to 10 redirects,
  reads up to 25 MiB for web pages or 50 MiB for PDFs, and gives each fetch 60 seconds. A failed read is marked `error` or
  `blocked` on its watch. The other watches still run.
- With the [Tico AI Gateway](ai-gateway.md) connected, Tico's Signals read the pages instead: each watch is registered there
  once, the page is read daily there, and each check files the changes it found, the same way. A stopped watch is ended
  there. A watch Signals does not hold yet is read on the server as above.
- A `release` watch follows a product's releases: its address is `github:owner/repo` or a release feed. It needs the
  Gateway (Signals reads it every six hours), and each new release files like a page change.

Watches are never deleted. Stopping one ends it, and the same page can be watched again.

## Who can watch

The owner and the Librarian add and stop watches. Everyone who can read the market sees the list. The Librarian adds
watches for each core competitor while it sets up the first map ([playbook](../templates/catalog/librarian/playbooks/market-setup.md)).

| Limit | Value |
|---|---|
| Watched pages at once | 200 |
| Pages read a day | 50, the longest unchecked first |
| Page kinds | pricing, careers, changelog, docs, home, other, release |
| Smallest change filed | 40 characters |

## Commands

| Command | Does |
|---|---|
| `tico market watch add <entity id> <url> [--kind pricing]` | Watch a page of a market entity (`--kind release` with `github:owner/repo`) |
| `tico market watch list [--entity <id>]` | The watched pages, with when each was checked and changed |
| `tico market watch stop <id>` | Stop watching a page |
| `tico market watch check` | Read the watched pages now, in the background |

The same four are hub tools (`tico_market_watch_add`, `tico_market_watch_list`, `tico_market_watch_stop`,
`tico_market_watch_check`).

## API

| Route | Does |
|---|---|
| `GET /api/v2/market/watches` | The watches (`entity_id` filters). Market readers |
| `POST /api/v2/market/watches` | `{entity_id, url, kind}`. Owner or Librarian. 422 for an internal address, 409 when already watched or at the limit |
| `POST /api/v2/market/watches/{id}/stop` | Stop it. Owner or Librarian |
| `POST /api/v2/market/watches/check` | Read now; returns 202. Owner or Librarian |

The daily run appears in **Settings → System → What Tico runs on its own** as Page monitors ([System routines](system-routines.md)). It does not
run on a test or rehearsal server.
