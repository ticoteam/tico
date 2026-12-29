# Custom frontend example

A plain HTML and JavaScript app, no build and no dependencies, that signs in to a Tico server and shows
the org chart, chats with a bot (with the reply streaming in), lists tasks and Needs you items, and shows a bot's Files (`GET /api/v2/bots/{bot}/files`).
It is the reference for [the custom frontend guide](https://github.com/ticoteam/tico/blob/main/docs/custom-frontend.md).

Start your own from a copy:

```bash
npx degit ticoteam/tico/examples/custom-frontend my-tico-view
cd my-tico-view
```

1. On the Tico server, allow this page's origin: `TICO_CORS_ORIGINS=http://localhost:5173` in `.env`,
   then `docker compose up -d`.
2. Put your server's address in `config.js`.
3. `python3 -m http.server 5173` in this directory, and open <http://localhost:5173>.

| File | What it is |
|---|---|
| `app.js` | The app. Start reading here: the client, live updates, views. |
| `tico-client.js`, `tico-client.d.ts` | The client: sign-in, calls, retries and the live stream. Generated from [`clients/js/tico-client.ts`](https://github.com/ticoteam/tico/blob/main/clients/js/tico-client.ts); do not edit it. To update it, copy both files again. |
| `AGENTS.md` | The rules for a coding agent. Open this folder in yours and say what you want to see. |

The client also runs in Node 22 or later, where it takes a personal token:

```js
import { TicoClient } from "./tico-client.js";
const tico = new TicoClient({ url: "https://tico.example.com", personalToken: process.env.TICO_TOKEN });
console.log(await tico.get("/api/v2/needs-you"));
```
