// A small frontend for Tico with no build step and no dependencies. Read it top to bottom:
// 1. the client  sign-in, calls and the live stream are ./tico-client.js; this file never calls fetch
// 2. live        one subscription for the tab on screen: load it in full, then apply what changes
// 3. views       org chart, chat with live replies, tasks, Needs you, a bot's Files
// Everything from the server is put on the page as text, never as HTML: a bot's reply is untrusted.
import { saved, TicoApiError, TicoClient } from "./tico-client.js";

const $ = (id) => document.getElementById(id);
const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };

// ---------------------------------------------------------------- 1. the client

let tico;                                      // made in start(), from config.js

function fail(err) {
  if (!err || err.name === "AbortError" || err.code === "session_changed") return;
  $("error").textContent = err.message || String(err);
  $("error").hidden = false;
}

function showSignIn() {
  for (const id of ["org", "chat", "tasks", "files", "needs", "tabs", "sign-out"]) $(id).hidden = true;
  for (const id of ["org", "messages", "chat-bots", "tasks", "files", "needs"]) $(id).replaceChildren();
  $("who").textContent = "";
  // The next person to sign in on this page must not find the last one's chat or unsent words. A new object also tells
  // a send still on its way that its chat is gone.
  chat = noChat();
  unsent = null;
  $("chat-title").textContent = "Pick a bot";
  $("text").value = "";
  $("send").hidden = true;
  $("signin").hidden = false;
  unwatch();
}

// ---------------------------------------------------------------- 2. live

// The stream says where it stands, so the page can say when what it shows may be old.
const LIVE = {
  connecting: "Connecting…", seeding: "Loading…", live: "Live", resync: "Catching up…",
  backoff: "Offline, trying again…", resuming: "Reconnecting…", stopped: "",
};
const STOPPED = { forbidden: "You do not have access to live updates here.", refused: "This Tico refused live updates." };
let subscription = null;
let watching = null;           // aborted when the subscription closes, so a read it started draws nothing

function unwatch() {
  subscription?.close();
  watching?.abort();
  subscription = watching = null;
  $("live").textContent = "";
}

// Follow what the open tab shows, and nothing else. `topics` is required: name only what you draw.
//   load(signal)  reads the tab in full. It runs first, and again after a reset. When it fails, the client runs it again.
//   apply(event, signal)  puts one change on the page. Return its promise when it reads: when that fails, the client
//                 loads the tab again, and says "Live" only once the page is right.
function watch({ topics, filters, load, apply }) {
  unwatch();
  const { signal: closed } = (watching = new AbortController());
  subscription = tico.subscribe({
    topics, filters,
    onSnapshot: ({ signal }) => load(signal),
    onEvent: (event) => apply(event, closed),
    onError: fail,
    onStateChange: (state, stopped) => {
      if (state === "live") $("error").hidden = true;
      $("live").textContent = STOPPED[stopped] || LIVE[state];
    },
  });
}

// ---------------------------------------------------------------- 3. views

const tabs = {
  org: loadOrg,
  chat: loadChatBots,
  tasks: loadTasks,
  files: loadFiles,
  needs: loadNeeds,
};

function open(tab) {
  $("error").hidden = true;
  for (const id of Object.keys(tabs)) $(id).hidden = id !== tab;
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("on", b.dataset.tab === tab);
  unwatch();
  tabs[tab]().catch(fail);
}

// Org chart: /api/v2/org returns people and bots, each with org_parent ("p:<person>", "b:<bot>", "g:<group>" or "").
async function loadOrg() {
  const org = await tico.get("/api/v2/org");
  const nodes = [
    ...org.people.map((p) => ({ key: "p:" + p.id, parent: p.org_parent, label: p.name, sub: p.title, kind: "person" })),
    ...org.bots.map((b) => ({ key: "b:" + b.id, parent: b.org_parent, label: b.display_name, sub: b.description, kind: "bot", status: b.status })),
    ...(org.org_groups || []).map((g) => ({ key: "g:" + g.id, parent: g.org_parent, label: g.name, sub: "", kind: "group" })),
  ];
  const known = new Set(nodes.map((n) => n.key));
  const children = new Map();
  for (const n of nodes) {
    const parent = known.has(n.parent) ? n.parent : "";
    children.set(parent, [...(children.get(parent) || []), n]);
  }
  const build = (parent) => {
    const list = el("ul", null, parent ? "" : "tree");
    for (const n of children.get(parent) || []) {
      const li = el("li", n.label);
      li.append(el("span", n.kind === "bot" ? "bot" + (n.status ? " " + n.status : "") : n.kind, "badge"));
      if (n.sub) li.append(el("small", " " + n.sub));
      if (children.has(n.key)) li.append(build(n.key));
      list.append(li);
    }
    return list;
  };
  $("org").replaceChildren(el("h1", "Org chart"), build(""));
}

// Chat: the bot's personal chat room. Send with POST /api/v2/chat/{bot}; watch it with a subscription.
const noChat = () => ({ bot: "", cid: "", messages: [], live: "" });
let chat = noChat();
let unsent = null;                             // a send that failed: the same words to the same bot reuse its key

async function loadChatBots() {
  const bots = await tico.get("/api/v2/bots");
  $("chat-bots").replaceChildren(...bots.map((b) => {
    const li = el("li"), btn = el("button", b.display_name || b.slug);
    btn.addEventListener("click", () => openChat(b).catch(fail));
    li.append(btn);
    return li;
  }));
  // Back on this tab, with a chat open. Another tab may be open by now, and the one subscription is then its own.
  if (chat.cid && !$("chat").hidden) watchChat();
}

async function openChat(bot) {
  unwatch();
  const mine = (chat = { bot: bot.slug, cid: "", messages: [], live: "" });
  $("chat-title").textContent = "Chat with " + (bot.display_name || bot.slug);
  $("send").hidden = false;
  renderChat();
  const { conversations } = await tico.get("/api/v2/conversations", { query: { chat_with: bot.slug } });
  if (chat !== mine || !conversations[0]) return;
  chat.cid = conversations[0].id;
  if (!$("chat").hidden) watchChat();
}

function renderChat() {
  const box = $("messages");
  const nodes = chat.messages.map((m) => el("div", m.body, "msg" + (m.sender_id.startsWith("bot:") ? "" : " me")));
  if (chat.live) nodes.push(el("div", chat.live, "msg live"));
  box.replaceChildren(...nodes);
  box.scrollTop = box.scrollHeight;
}

async function sendMessage(text) {
  const mine = chat;
  const again = unsent && unsent.bot === mine.bot && unsent.text === text ? unsent.key : undefined;
  unsent = null;
  let sent;
  try {
    // saved(): a company rule can hold a message, and then nothing was sent though the answer is a 200.
    sent = saved(await tico.post("/api/v2/chat/" + encodeURIComponent(mine.bot), { text }, { idempotencyKey: again }));
  } catch (err) {
    if (chat === mine) {                       // still this chat, and this person
      if (err.idempotencyKey) unsent = { bot: mine.bot, text, key: err.idempotencyKey };
      if (!$("text").value) $("text").value = text;   // give the words back
    }
    throw err;
  }
  if (chat !== mine) return;
  if (!chat.messages.some((m) => m.id === sent.message.id)) chat.messages.push(sent.message);
  renderChat();
  if (!chat.cid) {
    chat.cid = sent.conversation.id;
    if (!$("chat").hidden) watchChat();
  }
}

// The snapshot is the newest messages and `execution.text`, the reply so far. Each change to this chat reads it again,
// and the stream waits for that read: a change whose read failed is not on the page, so it must not count as applied.
function watchChat() {
  const mine = chat;
  const path = "/api/v2/conversations/" + encodeURIComponent(mine.cid) + "/snapshot";
  const load = async (signal) => {
    const snap = await tico.get(path, { signal });
    if (chat !== mine || signal.aborted) return;
    chat.messages = snap.messages;
    const run = snap.execution;
    chat.live = run && ["leased", "running"].includes(run.state) ? run.text || run.label || "" : "";
    renderChat();
  };
  watch({ topics: ["messages", "runs"], filters: { conversation: mine.cid }, load, apply: (_event, signal) => load(signal) });
}

async function loadTasks() {
  const { tasks } = await tico.get("/api/v2/tasks", { query: { status: "open", limit: 100 } });
  const table = el("table");
  table.append(row(["Task", "Owner", "Status"], "th"));
  for (const t of tasks) table.append(row([t.title, t.owner_name || t.owner_id, t.status]));
  $("tasks").replaceChildren(el("h1", "Tasks"), tasks.length ? table : el("p", "Nothing open."));
}

// Files: what a bot created or delivered, newest activity first (GET /api/v2/bots/{bot}/files). The list is
// already filtered to what the caller may see. A linked document opens at its provider; a stored file
// is fetched with the bearer session (a plain link would not carry it) and saved from memory.
async function loadFiles(bot) {
  // Your server may be older than this page: ask before using something new, and say so when it is missing.
  if (!(await tico.has("GET /api/v2/bots/{bot}/files"))) {
    $("files").replaceChildren(el("h1", "Files"), el("p", "This Tico server has no list of files yet. Update it to see them here."));
    return;
  }
  const bots = await tico.get("/api/v2/bots");
  const slug = typeof bot === "string" ? bot : (bots[0] && bots[0].slug);
  const pick = el("select");
  pick.setAttribute("aria-label", "Bot");
  for (const b of bots) pick.append(new Option(b.display_name, b.slug, false, b.slug === slug));
  pick.onchange = () => loadFiles(pick.value).catch(fail);
  const { files, total } = slug ? await tico.get("/api/v2/bots/" + encodeURIComponent(slug) + "/files", { query: { limit: 10 } }) : { files: [], total: 0 };
  const list = el("ul", null, "files");
  for (const f of files) {
    const li = el("li", f.title + " ");
    if (!f.synced) li.append(el("small", "not synced"));
    else if (f.open && f.open.type === "external" && /^https?:/i.test(f.open.url)) {   // a bot chose this address
      const a = el("a", "Open in " + (f.provider_label || "browser"));
      a.href = f.open.url; a.target = "_blank"; a.rel = "noopener noreferrer";
      li.append(a, el("small", " " + f.note));
    } else if (f.open && f.open.type !== "external") {
      const button = el("button", "Download");
      button.onclick = () => saveFile(f).catch(fail);
      li.append(button);
    }
    li.append(el("small", " edited " + new Date(f.last_activity_at).toLocaleString() + (f.task_title ? " for " + f.task_title : "")));
    list.append(li);
  }
  $("files").replaceChildren(el("h1", "Files"), pick, el("p", total + " file" + (total === 1 ? "" : "s")), files.length ? list : el("p", "Nothing yet."));
}

async function saveFile(f) {
  const link = el("a");
  link.href = URL.createObjectURL(await tico.download(f.open.url));
  link.download = f.name || f.title;
  link.click();
  URL.revokeObjectURL(link.href);
}

// Needs you: a `needs` change carries the whole list, as GET /api/v2/needs-you answers it, so it is drawn as it comes.
async function loadNeeds() {
  watch({
    topics: ["needs"],
    load: async (signal) => {
      const { items } = await tico.get("/api/v2/needs-you", { signal });
      if (!signal.aborted) renderNeeds(items);
    },
    apply: (event) => renderNeeds(event.data.items),
  });
}

function renderNeeds(items) {
  const list = el("ul");
  // Each item is an ask of you, a task to fix, a Paused cause or a mention; `line` says what is wanted, `task` is its task.
  for (const i of items) {
    const title = (i.task && i.task.title) || "";
    list.append(el("li", i.kind + ": " + [title, i.line !== title && i.line].filter(Boolean).join(" - ")));
  }
  $("needs").replaceChildren(el("h1", "Needs you"), items.length ? list : el("p", "Nothing is waiting on you."));
}

function row(cells, tag = "td") {
  const tr = el("tr");
  for (const c of cells) tr.append(el(tag, c));
  return tr;
}

// ---------------------------------------------------------------- start

async function start() {
  if (!window.TICO_URL) return fail(new Error("Set TICO_URL in config.js"));
  // Every way a session ends (signed out, expired, refused) comes here, whichever call found out.
  tico = new TicoClient({ url: window.TICO_URL, onSessionEnd: showSignIn });
  $("sign-in").addEventListener("click", () => tico.login().catch(fail));
  $("sign-out").addEventListener("click", async () => {
    if (!(await tico.signOut())) fail(new Error("Signed out here, but Tico did not confirm it. Sign out on Tico's own page too."));
  });
  $("send").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("text").value.trim();
    if (!text) return;
    $("text").value = "";
    sendMessage(text).catch(fail);
  });
  for (const b of document.querySelectorAll("#tabs button")) b.addEventListener("click", () => open(b.dataset.tab));
  // A Tico on this computer with no sign-in provider (TICO_AUTH_PROXY=none) takes the owner token instead.
  if (/^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(tico.url)) {
    $("dev").hidden = false;
    $("dev-go").addEventListener("click", () => {
      try { tico.useLocalToken($("dev-token").value); } catch (err) { return fail(err); }
      $("dev-token").value = "";
      begin();
    });
  }
  try {
    if ((await tico.handleCallback()) === "restarting") return;    // the browser is leaving for a new code
  } catch (err) { fail(err); }
  begin();
}

async function begin() {
  if (!tico.signedIn) return showSignIn();
  try {
    const [me, config] = await Promise.all([tico.get("/api/v2/me"), tico.get("/api/v2/config")]);
    $("company").textContent = config.app_name || config.company_name;
    $("who").textContent = me.email || me.actor;
    $("signin").hidden = true;
    $("tabs").hidden = false;
    $("sign-out").hidden = false;
    open("org");
  } catch (err) {
    if (err instanceof TicoApiError && err.status === 401) return; // onSessionEnd has shown sign-in
    fail(err);
  }
}

start();
