# Try Tico in a minute

[Explore a sample team in your browser](https://tico.dev/demo#/goals) without installing anything. Under **Double demos from organic search**, choose **Open goal** to see the owner and contributing agents. This read-only example uses fictional data.

## Run the app locally with Docker

Demo mode runs Tico on your own computer with a made-up company, Acme Lights, already in it: a holiday projector
maker with a consumer side (families buy kits online) and a business side (shops, hotels and towns buy installs).
Four people run it, Ana, Ben, Cara and Eli, with more than fifty AI employees on the team chart. It comes with a week
of bot updates, tasks in every state, a decision waiting in your Inbox, goals and plans, rules, routines, what the
Assistant learned, chats, meetings with transcripts, pages, files with versions, sample email and Slack threads, and
two connected computers. No domain, no DNS, no sign-in, no model account.

```bash
docker run --rm -p 127.0.0.1:8765:8765 ghcr.io/ticoteam/tico:latest demo
```

Open <http://localhost:8765>. You are signed in as Ana, Acme's owner. Press Ctrl+C and everything is
gone. (Use a version tag instead of `latest` to pin one.) Docker is the simplest way because the image
already holds everything; there is nothing to configure, so no compose file is needed. Without Docker,
from a checkout with `pip install -r backend/requirements.txt`: `python3 -m backend.demo`.

With the demo running on the default port, try these two links on the same computer.

1. Open [Goals & Plans](http://localhost:8765/#/goals) to see who owns the goal of shipping 6,000 units and
   completing 40 business installs.
2. Open [the firmware rollout](http://localhost:8765/#/task/1). Eli asks whether to add a follow-up from a
   meeting. Read the rule about stopping if crashes rise, then choose **Request changes** or **Approve**.
   The decision stays in the sample company. Nothing is deployed.

To publish it on another port, pass the browser address with `demo --url`:

```bash
docker run --rm -p 127.0.0.1:18765:8765 ghcr.io/ticoteam/tico:latest demo --url http://localhost:18765
```

The startup message prints the supplied `--url`; without it, it prints the local listening port.
Open <http://localhost:18765>. Private demos accept browser writes from loopback addresses on any
published port. Ordinary local installs still check their configured port.

![Updates](images/updates-desktop-light.png)

## What happens in the demo

- Look for **Acme Lights** in the company menu. Ana Rivera is its owner.
- Everything is fictional: humans are `@acme.example`, and dates are relative to when the demo is built, so its
  week ends on the day it starts.
- Nothing leaves the computer. The update check is off, there is no telemetry, and the process
  refuses every connection to a non-local address.
- Bots do not run. There is no scheduler; **Run now** says so; a message to a bot is answered with one
  line saying it is a demo. Settings > Status > Health > Details shows the two sample computers as online and mostly green.
- It listens on loopback only. Started with `--host 0.0.0.0` it exits with an explanation. In the container it binds
  inside, and answers only requests addressed to `localhost`, so publish the port on `127.0.0.1` as above.
- `--public-demo --url https://demo.example.com` serves other humans on purpose. Everyone is Ana, so a public
  demo is read-only.

Poking around is safe: changes go to a temporary database.

`--data-dir PATH` keeps the sample company and your edits between starts. Its dates keep their original build
time; use an empty directory to start a fresh week.

## Keeping the demo current

Each area of the app has a module in `backend/modules/demo/demo_sections/` with a `seed(builder)` function. The module owns its
words and its rows, and rows go through the same API a real install uses. A feature that adds or changes a page
adds or updates its module in the same change. `backend/tests/test_demo_coverage.py` maps every navigation page to
the list endpoint behind it and fails when a page has nothing to show, so a new page without demo data is caught
before it merges.

## Screenshots

The pictures in this repository's docs were taken from demo mode, so they show only the fictional Acme company.
Take a new one from a running demo at a desktop or phone width, and name it `<page>-<desktop|phone>-<light|dark>.png`
in `docs/images/`.

![Health](images/settings-health-desktop-light.png)
