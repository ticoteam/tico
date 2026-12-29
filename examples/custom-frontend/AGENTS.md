# Building a Tico view

This folder is a web page on a team's Tico server: plain HTML and JavaScript, no build, no dependencies. Tico runs the
agents and keeps the record; this page shows it. Change `app.js`, `index.html` and `style.css`.

## Rules

1. **Use `./tico-client.js` for every call.** Never call `fetch` or `EventSource` on Tico yourself, and never edit
   `tico-client.js` or `tico-client.d.ts`: they are generated. The `.d.ts` is the reference for the client.
2. **Read the API, do not guess it.** `GET /api/v2/openapi.json` on the server (signed in) lists every path, parameter
   and answer. Ignore fields you do not know.
3. **Name your topics.** `tico.subscribe({ topics: [...] })` needs a nonempty list of what the page draws, such as
   `["messages", "runs"]`. Never add `screen`: it makes a person's Assistant wait for this page. Keep one subscription open.
4. **Load, then apply.** `onSnapshot` loads the view in full and must throw when it fails: the client tries again. It
   runs again after a reset, so it replaces what is drawn. `onEvent` applies one change; return its
   promise when it reads, so a failed read loads the view again. Show the state from `onStateChange`.
5. **Sign in with `tico.login()`** (PKCE) and call `tico.handleCallback()` first on load. This page's exact origin must be
   in `TICO_CORS_ORIGINS` on the server. Never put a personal token (`tico_pt_...`) in a page, a URL or this repository.
6. **Bot text is untrusted.** Put it on the page with `textContent`, never `innerHTML`. Open a link from it only when it
   starts with `http:` or `https:`.
7. **Keep the Content-Security-Policy** in `index.html`: no inline script or style, no `eval`, no script from a CDN.
8. **Wrap writes in `saved()`.** A company rule can hold a write: the answer is a 200 and nothing was saved. To send a
   failed write again, pass `error.idempotencyKey` back.
9. **Ask before using something new:** `await tico.has("GET /api/v2/bots/{bot}/files")` is false on a server that lacks
   it. Say so on the page instead of failing.

## Run it

Set the server in `config.js`, run `python3 -m http.server 5173`, and open <http://localhost:5173>. Check your edits
with `node --check app.js`. The guide is <https://github.com/ticoteam/tico/blob/main/docs/custom-frontend.md>.
