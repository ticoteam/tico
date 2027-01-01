// The web app's journeys: the few runs that prove it works end to end (plan/cutover.html, step 2). Each one starts its
// own made-up company (hub/seeded.py: Acme, Dana the owner, nothing real), signs in as Dana with the local owner link,
// and clicks through the app's build as a person does. A journey fails on any page error, console error or API refusal
// it did not expect. What a click wrote is read back from the server (/_e2e/sql, /_e2e/sent: only that test server has
// them). Run: `npm run e2e` (builds first), `npm run e2e:repeat` (each journey three times).
//
// The rule: find the app's chrome (nav rows, page titles, rows, cards, columns, sheets, layers, the buttons that open
// them) by its `data-target="<kind>:<id>"` where it is something Tico acts on (the mark its Dot flies to,
// src/motion/target.ts), and otherwise by its `data-testid` (layers, the task modal's parts, a live row). Never by its
// words or CSS classes, which a redesign changes. Assert words only when the words are the behaviour: a message, a
// subject, a count's accessible name, an empty state. A role is fine; a name in it is fine when that name is what is
// checked.
/// <reference lib="dom" />
import { PDFDocument } from 'pdf-lib';
import { type BrowserContext, type Locator, type Page } from '@playwright/test';
import { clean, DESKTOP, expect, open, PHONE, test, type Seeded } from './hub/fixture.ts';

const taskLink = (number: number) => `/task/${number}`;
/** The element marked `data-target="<kind>:<id>"`. */
const target = (scope: Page | Locator, key: string) => scope.locator(`[data-target="${key}"]`);
/** Every element marked with one kind (`task` finds `task:12`, never `task-page:12`). */
const kind = (scope: Page | Locator, name: string) => scope.locator(`[data-target^="${name}:"]`);
/** Every element whose `data-testid` is `<name>:<id>`, for one name: chrome Tico never acts on. */
const tid = (scope: Page | Locator, name: string) => scope.locator(`[data-testid^="${name}:"]`);
/** A page's title (its h1): `page:<path>`. */
const title = (page: Page, path: string) => target(page, `page:${path}`);
/** The title of whatever page is shown (/tasks opens the first pipeline's board). */
const anyTitle = (page: Page) => kind(page, 'page').and(page.getByRole('heading', { level: 1 }));

/** A call to the test server as Dana (her bearer): the API, or the test routes under /_e2e. */
async function call<T = unknown>(hub: Seeded, path: string, method = 'GET'): Promise<T> {
  const r = await fetch(`${hub.url}${path}`, { method, headers: { Authorization: `Bearer ${hub.tokens.dana}` } });
  expect(r.ok, `${method} ${path}: ${r.status}`).toBe(true);
  return (await r.json()) as T;
}
const api = <T = unknown>(hub: Seeded, path: string) => call<T>(hub, `/api/v2/${path}`);
/** A POST to the API as Dana: a JSON body, or a form (a file). */
async function post<T = unknown>(hub: Seeded, path: string, body: unknown): Promise<T> {
  const form = body instanceof FormData;
  const r = await fetch(`${hub.url}/api/v2/${path}`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${hub.tokens.dana}`, 'Idempotency-Key': `e2e-${path}-${Date.now()}`, ...(!form && { 'Content-Type': 'application/json' }) },
    body: form ? body : JSON.stringify(body),
  });
  expect(r.ok, `POST ${path}: ${r.status}`).toBe(true);
  return (await r.json()) as T;
}
/** The layers open (`layer:<depth>`): the task, a file over it. */
const layers = (page: Page) => tid(page, 'layer');
/** A layer's title on the dim over it (`layer-title:<depth>`). */
const layerTitles = (page: Page) => tid(page, 'layer-title');
/** The task open over the page (plan: the task modal), by its title. Not by role: a toast is a dialog too, and a layer
    over the task (a file) hides the task from the accessibility tree while it is open. */
const modal = (page: Page, name?: string) => {
  const over = layers(page).filter({ has: tid(page, 'task-page') });
  return name ? over.filter({ has: layerTitles(page).getByText(name, { exact: true }) }) : over;
};
/** The list beside the open task (`task-list:<task>`). */
const taskList = (over: Locator) => tid(over, 'task-list');
/** A page, a file or an email of the task open (`task-tab:<slug>`): on a computer in Details' place, on a phone in a
    layer of its own. */
const preview = (page: Page) => kind(page, 'task-tab');
/** An email's subject (`email:<send>#subject`). */
const subjectOf = (scope: Locator) => scope.locator('[data-target^="email:"][data-target$="#subject"]');
const comments = (task: Locator) => task.getByRole('complementary', { name: 'Comments', exact: true });
const approveEmail = (sheet: Locator) => sheet.getByRole('button', { name: 'Approve', exact: true });
/** The address's search, as the app wrote it. */
const searchOf = (page: Page) => Object.fromEntries(new URL(page.url()).searchParams);
const sql = <T = Record<string, unknown>>(hub: Seeded, query: string) => call<T[]>(hub, `/_e2e/sql?q=${encodeURIComponent(query)}`);

/** Each of a list's `n` previews drawn: its picture or poster read and decoded, never a grey tile. The list is
    scrolled to first, so a lazy one (a task's) reads what it shows. */
const shown = async (list: Locator, n: number) => {
  await list.scrollIntoViewIfNeeded();
  await expect
    .poll(() => list.locator('img').evaluateAll((imgs) => imgs.map((i) => (i as HTMLImageElement).complete && (i as HTMLImageElement).naturalWidth > 0)))
    .toEqual(Array(n).fill(true));
};

test('sign in; old and /next links still work; the pipeline title fits when Search opens from More', async ({ browser, hub }) => {
  const [draft] = hub.facts.board.tasks;
  const page = await open(browser, hub, '/');
  await expect(page).toHaveURL(`${hub.url}/`);
  await expect(page.getByRole('textbox', { name: 'Message Tico' })).toBeVisible();
  const me = target(page, 'shell:me');
  await expect(me).toBeVisible();
  await expect(me).toHaveAccessibleName('Dana');

  // Old links in messages still open the same task over the signed-in home.
  await page.goto(`${hub.url}/#/task/${draft!.number}`);
  await expect(modal(page, draft!.title)).toBeVisible();
  expect(searchOf(page).task).toBe(String(draft!.number));
  // the old address was the way here, not home's anchor: it leaves the address (lib/openOver, oldAddress opensTask)
  await expect(page).toHaveURL(`${hub.url}/?task=${draft!.number}`);
  await page.goto(`${hub.url}/#/decide`);
  await expect(page).toHaveURL(new RegExp('/tasks(/|\\?|$)'));
  // A link from when the app lived at /next drops the prefix and keeps its query.
  await page.goto(`${hub.url}/next/tasks/launch?view=list`);
  await expect(page).toHaveURL(`${hub.url}/tasks/launch?view=list`);
  await expect(title(page, '/tasks/launch')).toHaveText('Launch');
  await expect(page.getByText(draft!.title)).toBeVisible();
  clean(page);
});

/** The Inbox's card on top (`inbox-item:<ref>`), the email case it shows by its subject; Approve is in the sheet's row of
    actions under it (test id `inbox-acts:<ref>`). */
const inboxCard = (page: Page) => kind(page, 'inbox-item');
const inboxActs = (page: Page) => tid(page, 'inbox-acts');
const okAt = async (hub: Seeded, approval: string) => (await sql(hub, `SELECT ok_at FROM ok_grants WHERE requirement_id='${approval}'`))[0]?.ok_at ?? null;

test('Inbox: approve the email cases in order, keep assigned tasks until closed', async ({ browser, hub }) => {
  const { mail } = hub.facts;
  const page = await open(browser, hub, '/inbox?lane=tasks');
  await page.getByTestId('inbox-batch-open-individually').click();
  const card = inboxCard(page);
  const subject = subjectOf(card);
  await expect(subject).toHaveText(/\S/);
  const [first, second] = (await subject.textContent()) === mail.next.subject ? [mail.next, mail] : [mail, mail.next];
  // the email Approve sends is on the card, and the task a quiet link away
  await expect(card.getByRole('region', { name: 'Email body' })).toBeVisible();
  await expect(card.getByRole('link', { name: 'Open task' })).toHaveAttribute('href', taskLink(first!.number));
  await page.screenshot({ path: test.info().outputPath('inbox-approval-1440.png') });
  const approve = approveEmail(inboxActs(page));
  await expect(approve).toBeEnabled();
  await approve.click();
  // taken: the next case's card shows in its place, on the same page
  await expect(subject).toHaveText(second!.subject);
  expect(new URL(page.url()).pathname).toBe('/inbox');
  // The OK is Dana's own, bound to the copy she was shown; the other still waits
  await expect.poll(() => okAt(hub, first!.approval)).not.toBeNull();
  expect(await okAt(hub, second!.approval)).toBeNull();
  await expect(approve).toBeEnabled();
  await approve.click();
  // The email cases leave the queue. Dana's two open Launch assignments still belong there, in either order.
  const queue = page.getByRole('list', { name: 'Queue items' });
  await expect(queue.getByRole('listitem')).toHaveCount(hub.facts.board.tasks.length);
  for (const task of hub.facts.board.tasks) await expect(queue.getByText(task.title, { exact: true })).toBeVisible();
  await expect(card.getByText('Assigned to you')).toBeVisible();
  // the send's toast stays, with its Undo
  await expect(page.getByRole('button', { name: 'Undo' }).first()).toBeVisible();
  await expect.poll(() => okAt(hub, second!.approval)).not.toBeNull();
  // and the server's sender takes them from the queue: each reaches the (fake) mail provider once
  expect(await call(hub, '/_e2e/drain', 'POST')).toEqual({ sent: 2 });
  const sent = await call<{ mime: string }[]>(hub, '/_e2e/sent');
  expect(sent.map((m) => m.mime.includes(`Subject: ${first!.subject}`))).toContain(true);
  for (const task of hub.facts.board.tasks) await post(hub, `tasks/${task.id}/move`, { to: 'closed', why: 'Launch cancelled' });
  await page.reload();
  await expect(page.getByText('Nothing waiting on you')).toBeVisible();
  clean(page);
});

test('Inbox: Undo on the sent case, with the next card showing, takes the OK back', async ({ browser, hub }) => {
  const { mail } = hub.facts;
  const page = await open(browser, hub, '/inbox?lane=tasks');
  await page.getByTestId('inbox-batch-open-individually').click();
  const card = inboxCard(page);
  const subject = subjectOf(card);
  await expect(subject).toHaveText(/\S/);
  const [first, second] = (await subject.textContent()) === mail.next.subject ? [mail.next, mail] : [mail, mail.next];
  await expect(approveEmail(inboxActs(page))).toBeEnabled();
  await approveEmail(inboxActs(page)).click();
  await expect(subject).toHaveText(second!.subject);
  const grant = async () => (await sql<{ ok_at: string | null; revoked_at: string | null }>(hub, `SELECT ok_at, revoked_at FROM ok_grants WHERE requirement_id='${first!.approval}'`))[0];
  await expect.poll(async () => (await grant())?.ok_at ?? null).not.toBeNull();
  // the send's toast keeps its Undo in reach while the next card shows
  await page.getByRole('button', { name: 'Undo' }).first().click();
  // the OK taken back is revoked for good (answers.undo)
  await expect.poll(async () => (await grant())?.revoked_at ?? null).not.toBeNull();
  clean(page);
});

test("a task on an agent's page opens over it; Close leaves the page as it was", async ({ browser, hub }) => {
  const title = 'Check the launch checklist';
  await post(hub, 'tasks', { title, owner: 'engineering-manager', pipeline: 'launch' });
  const page = await open(browser, hub, '/team/engineering-manager');
  const row = kind(page, 'task').and(page.locator(`[title="${title}"]`));
  await expect(row).toBeVisible();
  const before = page.url();
  await row.click();
  const over = modal(page, title);
  await expect(over).toBeVisible();
  // over the agent's page, with the agent's tasks as its list
  expect(new URL(page.url()).pathname).toBe('/team/engineering-manager');
  expect(searchOf(page).list).toMatch(/engineering-manager/);
  await expect(kind(taskList(over), 'task').filter({ hasText: title })).toHaveAttribute('aria-current', 'true');
  await over.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(over).toHaveCount(0);
  await expect(page).toHaveURL(before);
  await expect(row).toBeVisible();
  clean(page);
});

test("an agent's newest pictures and videos appear in its sidebar and task gallery and open in the viewer", async ({ browser, hub }) => {
  const made = await call<{ id: string; number: number; title: string; video: string }>(hub, `/_e2e/made?title=${encodeURIComponent('Beach clean promo')}`, 'POST');
  const page = await open(browser, hub, '/team/engineering-manager');
  // the sidebar's Made recently: the video and the two pictures as tiles, each captioned with its task
  const recent = target(page, 'files:engineering-manager').getByRole('list', { name: 'Pictures and videos' });
  await expect(recent.getByRole('button')).toHaveCount(3);
  await expect(target(recent, `thumb:${made.video}`).locator('img')).toHaveAttribute('src', /\/poster\?v=1$/);
  await expect(recent.getByRole('link', { name: made.title })).toHaveCount(3);
  await expect(recent.locator('img[loading]')).toHaveCount(0);
  await shown(recent, 3);
  // a picture opens in the viewer over the page
  await recent.getByRole('button', { name: /beach.close/i }).click();
  await expect(page.locator('.pv-img')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.locator('.pv-img')).toHaveCount(0);

  // The task's gallery lives in Details, under Pages and files.
  await recent.getByRole('link', { name: made.title }).first().click();
  const over = modal(page, made.title);
  await expect(over).toBeVisible();
  const gallery = kind(over, 'task-files');
  await gallery.getByRole('button', { expanded: false }).click();
  const strip = gallery.getByRole('list', { name: 'Pictures and videos' });
  await expect(strip.getByRole('button')).toHaveCount(3);
  // a task's strip reads each picture as it nears the screen; the sidebar's six at most read at once
  await expect(strip.locator('img[loading="lazy"]')).toHaveCount(3);
  await shown(strip, 3);
  // the video opens one layer up, on the tab the task was on
  const tab = searchOf(page)['task.tab'];
  await strip.getByRole('button', { name: /beach.cut/i }).click();
  await expect(layers(page)).toHaveCount(2);
  expect(searchOf(page)).toMatchObject({ 'task.file': made.video });
  expect(searchOf(page)['task.tab']).toBe(tab);
  // one title over the dim, the video's: the task's bar stays under the layer over it
  await expect(layerTitles(page).filter({ visible: true })).toHaveCount(1);
  await expect(layerTitles(page).filter({ visible: true })).not.toHaveText(made.title);
  // the video shows its still until it plays
  await expect(page.locator('video.fv-img')).toHaveAttribute('poster', /\/poster\?v=1$/);
  await page.keyboard.press('Escape');
  await expect(layers(page)).toHaveCount(1);
  clean(page);
});

test("a picture opened from a task dims the whole task window under one dim; Esc, Close and the dim close only the picture", async ({ browser, hub }) => {
  const made = await call<{ id: string; number: number; title: string }>(hub, `/_e2e/made?title=${encodeURIComponent('Beach clean promo')}`, 'POST');
  // a picture already sent in one of the task's comments
  const { files } = await api<{ files: { id: string; name: string }[] }>(hub, `tasks/${made.id}/files`);
  const still = files.find((f) => f.name === 'beach-close.png');
  await post(hub, `tasks/${made.id}/comments`, { text: `The close shot:\n\n![Beach close](/api/v2/files/${still!.id})` });
  for (const phone of [false, true]) {
    const page = await open(browser, hub, `/tasks/launch/${made.number}/comments`, phone ? PHONE : { viewport: { width: 1280, height: 800 } });
    const over = modal(page, made.title);
    await expect(over).toBeVisible();
    const picture = over.getByRole('img', { name: 'Beach close' });
    /** Where the task's window shows (its title, Details, comments), what paints on top there, topmost first: the
        picture's dim (`layer-dim:2`) over the task (`layer:1`), or the task over its own dim. Hit testing reads paint
        order, so a dim drawn under the task's window, or none, reads as the task first. */
    const onTop = () =>
      page.evaluate(() => {
        const task = document.querySelector('[data-testid="layer:1"]')!;
        const box = task.getBoundingClientRect();
        const spots = [
          [box.left + 24, box.top + 24],
          [box.left + box.width / 2, box.top + box.height / 2],
          [box.right - 24, box.bottom - 24],
        ];
        return spots.map(([x, y]) => {
          const marks = document.elementsFromPoint(x!, y!).map((el) => el.closest('[data-testid^="layer"]')?.getAttribute('data-testid'));
          return marks.find((m) => m === 'layer:1' || m === 'layer-dim:2') ?? null;
        });
      });
    /** How much each layer's dim shows, settled: the screen around the windows is dimmed once, never twice. */
    const dims = () => page.evaluate(() => [...document.querySelectorAll('[data-testid^="layer-dim:"]')].map((el) => `${el.getAttribute('data-testid')}=${getComputedStyle(el).opacity}`));
    /** How dark the task's window shows under the picture's layer near its foot, beside the picture: every fill painted
        over the task there, composited. One dim is the scrim's own .66; a second fill would make it about .88. */
    const darkness = () =>
      page.evaluate(() => {
        const task = document.querySelector('[data-testid="layer:1"]')!;
        const box = task.getBoundingClientRect();
        let clear = 1;
        for (const el of document.elementsFromPoint(box.left + 24, box.bottom - 24)) {
          if (task.contains(el)) break;
          const css = getComputedStyle(el);
          const alpha = Number(/rgba?\([^)]*?,\s*([\d.]+)\)$/.exec(css.backgroundColor)?.[1] ?? (css.backgroundColor.startsWith('rgb(') ? 1 : 0));
          clear *= 1 - alpha * Number(css.opacity);
        }
        return (1 - clear).toFixed(2);
      });
    const opened = async () => {
      await picture.click();
      await expect(layers(page)).toHaveCount(2);
      await expect(page.locator('.pv-img')).toBeVisible();
      await expect.poll(onTop).toEqual(['layer-dim:2', 'layer-dim:2', 'layer-dim:2']);
      await expect.poll(dims).toEqual(['layer-dim:1=0', 'layer-dim:2=1']);
      await expect.poll(darkness).toBe('0.66');
    };
    const closed = async () => {
      await expect(layers(page)).toHaveCount(1);
      await expect(over).toBeVisible();
      await expect.poll(dims).toEqual(['layer-dim:1=1']);
      await expect.poll(onTop).toEqual(['layer:1', 'layer:1', 'layer:1']);
      // the task's own bar is back
      await expect(layerTitles(page).filter({ visible: true })).toHaveText([made.title]);
    };
    await opened();
    await page.keyboard.press('Escape');
    await closed();
    await opened();
    await page.getByTestId('layer:2').getByRole('button', { name: 'Close', exact: true }).click();
    await closed();
    await opened();
    // a click, or on a phone a tap, on the dim beside the picture, over the task's window
    const box = (await over.boundingBox())!;
    if (phone) await page.touchscreen.tap(box.x + 24, box.y + box.height - 24);
    else await page.mouse.click(box.x + 24, box.y + box.height - 24);
    await closed();
    clean(page);
  }
});

test("a task's link from outside opens it over Tasks' list with the Inbox as its list; a file opens one layer up and Esc closes it first", async ({ browser, hub }) => {
  const [draft] = hub.facts.board.tasks;
  const page = await open(browser, hub, `/task/${draft!.number}`);
  await expect(page).toHaveURL(new RegExp(`/tasks/[^/?]+\\?task=${draft!.number}$`));
  const over = modal(page, draft!.title);
  await expect(target(taskList(over), 'list:pick')).toContainText('Inbox');
  // Back from a link opened cold goes nowhere in the app: Close takes the task away and leaves Tasks
  await over.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(over).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(`^${hub.url}/tasks/[^/?]+$`));

  // a file on the task, opened from its link: the task, and the file a layer over it
  const form = new FormData();
  form.append('file', new Blob(['Launch on Friday.\n'], { type: 'text/plain' }), 'launch-notes.txt');
  const added = await post<{ file_id: string }>(hub, `tasks/${draft!.id}/files`, form);
  await page.goto(`${hub.url}/tasks/launch/${draft!.number}/details?file=${added.file_id}`);
  await expect(layers(page)).toHaveCount(2);
  await expect(modal(page, draft!.title)).toBeAttached();
  expect(searchOf(page)).toMatchObject({ task: String(draft!.number), list: 'launch', 'task.file': added.file_id });
  await page.keyboard.press('Escape');
  await expect(layers(page)).toHaveCount(1);
  await expect(modal(page, draft!.title)).toBeVisible();
  expect(searchOf(page)['task.file']).toBeUndefined();
  await page.keyboard.press('Escape');
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(`${hub.url}/tasks/launch`);
  clean(page);
});

test('a toast that names its thing reads whole when it fits, and a long one ends in an ellipsis inside the window', async ({ browser, hub }) => {
  const [draft] = hub.facts.board.tasks;
  const page = await open(browser, hub, '/tasks', { viewport: { width: 1280, height: 800 } });
  await expect(page).toHaveURL(new RegExp(`^${hub.url}/tasks`));
  /** Remove a file from the task's viewer; its toast ("Removed: <name>") is measured in the window it stands in. */
  const removed = async (name: string) => {
    const form = new FormData();
    form.append('file', new Blob(['Launch on Friday.\n'], { type: 'text/plain' }), name);
    const added = await post<{ file_id: string }>(hub, `tasks/${draft!.id}/files`, form);
    await page.goto(`${hub.url}/tasks/launch/${draft!.number}/details?file=${added.file_id}`);
    await expect(layers(page)).toHaveCount(2);
    await layers(page).last().getByRole('button', { name: 'More', exact: true }).click();
    await page.getByRole('menuitem', { name: 'Remove file' }).click();
    const named = page.locator('.toast.is-named').filter({ hasText: name });
    await expect(named).toBeVisible();
    return named.evaluate((t) => {
      const line = t.querySelector('span')!;
      const box = t.getBoundingClientRect();
      return { cut: line.scrollWidth > line.clientWidth, inside: box.left >= 0 && box.right <= window.innerWidth, wide: box.width };
    });
  };
  // a short name has room: every letter shows, no ellipsis
  expect(await removed('notes.txt')).toMatchObject({ cut: false, inside: true });
  // a name wider than the window still stops inside it, cut with an ellipsis (wide letters: the server keeps names short)
  const long = await removed(`${'MW'.repeat(55)}.txt`);
  expect(long).toMatchObject({ cut: true, inside: true });
  expect(long.wide).toBeGreaterThan(1280 / 2);
  clean(page);
});

test('one history path: a row, a file from Details opened and closed, Close, then Back and Forward; a Cmd+K hit, Close, Back', async ({ browser, hub }) => {
  const [draft, date] = hub.facts.board.tasks;
  const form = new FormData();
  form.append('file', new Blob(['Launch on Friday.\n'], { type: 'text/plain' }), 'launch-notes.txt');
  await post(hub, `tasks/${draft!.id}/files`, form);
  const board = `${hub.url}/tasks/launch?view=list`;
  const page = await open(browser, hub, '/tasks/launch?view=list');
  await target(page, `task:${draft!.number}`).click();
  const over = modal(page, draft!.title);
  await expect(over).toBeVisible();
  const gallery = kind(over, 'task-files');
  await gallery.getByRole('button', { expanded: false }).click();
  await gallery.getByRole('link', { name: 'launch-notes', exact: true }).click();
  // on a computer it opens in Details' place, no layer over the task
  await expect(preview(page)).toContainText('Launch on Friday.');
  await expect(layers(page)).toHaveCount(1);
  await page.keyboard.press('Escape');
  await expect(preview(page)).toHaveCount(0);
  await expect(layers(page)).toHaveCount(1);
  await over.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);
  // Forward opens the task again as it was left; Back closes it, to the board
  await page.goForward();
  await expect(over).toBeVisible();
  expect(searchOf(page)).toMatchObject({ view: 'list', task: String(draft!.number) });
  expect(searchOf(page)['task.file']).toBeUndefined();
  await page.goBack();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);

  // a Cmd+K hit opens over the board, another hit takes its place: one Back closes it; Close, then Forward, opens it again
  const hit = async (title: string) => {
    await page.keyboard.press('ControlOrMeta+k');
    await target(page, 'search:field').getByRole('combobox').fill(title);
    await page.getByTestId('search-results').getByRole('option').filter({ hasText: title }).first().click();
    await expect(modal(page, title)).toBeVisible();
  };
  await hit(draft!.title);
  await hit(date!.title);
  await page.goBack();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);
  await hit(date!.title);
  await modal(page, date!.title).getByRole('button', { name: 'Close', exact: true }).click();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);
  await page.goForward();
  await expect(modal(page, date!.title)).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(board);
  clean(page);
});

test("an approval card in an agent's chat opens the case over the agent's page; Close goes back", async ({ browser, hub }) => {
  const { subject } = hub.facts.mail;
  const page = await open(browser, hub, '/team/engineering-manager');
  const card = page.locator('a[data-target^="approval:"]');
  await expect(card).toBeVisible();
  const before = page.url();
  await card.click();
  const over = modal(page);
  const email = preview(page);
  await expect(subjectOf(email)).toHaveText(subject);
  expect(new URL(page.url()).pathname).toBe('/team/engineering-manager');
  // the crumb's ✕, apart from the task's own Close
  await email.getByRole('button', { name: 'Close preview', exact: true }).click();
  await expect(email).toHaveCount(0);
  await expect(comments(over)).toBeVisible();
  await over.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(over).toHaveCount(0);
  await expect(page).toHaveURL(before);
  await expect(card).toBeVisible();
  clean(page);
});

test('board: drag a card to another stage, and Move to does the same', async ({ browser, hub }) => {
  const [draft, date] = hub.facts.board.tasks;
  const page = await open(browser, hub, '/tasks/launch?view=board');
  const col = (stage: string) => target(page, `stage:launch-${stage}`);
  const stageOf = async (id: string) => (await sql<{ stage_id: string }>(hub, `SELECT stage_id FROM tasks WHERE id='${id}'`))[0]?.stage_id;
  await expect(col('plan')).toContainText(draft!.title);

  await page.locator(`[data-task="${draft!.id}"]`).dragTo(col('build'));
  await expect(col('build')).toContainText(draft!.title);
  await expect.poll(() => stageOf(draft!.id)).toBe('launch-build');

  const card = page.locator(`[data-task="${date!.id}"]`);
  await card.hover();
  await card.getByRole('button', { name: 'Move to' }).click();
  await page.getByRole('menuitem', { name: 'Ship' }).click();
  await expect(col('ship')).toContainText(date!.title);
  await expect.poll(() => stageOf(date!.id)).toBe('launch-ship');
  // both stay where they went after a reload
  await page.reload();
  await expect(col('build')).toContainText(draft!.title);
  await expect(col('ship')).toContainText(date!.title);
  clean(page);
});

test("an agent answering: an @mention in a task's comments shows it got it, its reply being written, then the reply, on every page open on it; its own chat shows the same row", async ({ browser, hub }) => {
  const [draft] = hub.facts.board.tasks;
  const page = await open(browser, hub, `/task/${draft!.number}`);
  const chat = comments(modal(page, draft!.title));
  // the same task open on a phone: what it shows comes pushed, not from the click
  const phone = await open(browser, hub, `/task/${draft!.number}`, PHONE);
  const small = comments(modal(phone, draft!.title));
  const both = [chat, small];

  const box = chat.getByRole('textbox', { name: 'Comment', exact: true });
  await box.fill('@engineering-manager can you check the launch note reads well?');
  // The comment box keeps a draft while the comments load, but Enter only sends once they have.
  await expect(chat.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
  await box.press('Enter');
  await expect(kind(chat, 'message').filter({ hasText: 'can you check the launch note reads well?' }).first()).toBeVisible();
  for (const c of both) await expect(tid(c, 'live')).toContainText('Got it');

  const started = await call<{ attempt: string }>(hub, `/_e2e/turn?step=start&bot=engineering-manager&text=${encodeURIComponent('Reading the launch note now')}`, 'POST');
  for (const c of both) {
    await expect(tid(c, 'live')).toHaveCount(1);
    await expect(tid(c, 'live')).toContainText('Reading the launch note now');
  }

  const reply = 'The launch note reads well; one typo fixed in the second line.';
  await call(hub, `/_e2e/turn?step=done&attempt=${started.attempt}&text=${encodeURIComponent(reply)}`, 'POST');
  for (const c of both) {
    await expect(kind(c, 'message').filter({ hasText: reply })).toBeVisible();
    await expect(tid(c, 'live')).toHaveCount(0);
  }
  clean(page);
  clean(phone);

  // the agent's own chat draws the same row
  const dm = await open(browser, hub, '/team/engineering-manager');
  const agentChat = dm.getByRole('complementary', { name: 'Chat with engineering-manager' });
  const own = agentChat.getByRole('log');
  const say = agentChat.getByRole('textbox', { name: 'Message engineering-manager' });
  const send = agentChat.getByRole('button', { name: 'Send', exact: true });
  await say.fill('Is the launch date set?');
  // The composer accepts a draft while the chat loads, but only sends once its timeline is ready.
  await expect(send).toBeEnabled();
  await say.press('Enter');
  await expect(kind(own, 'message').filter({ hasText: 'Is the launch date set?' }).first()).toBeVisible();
  await expect(tid(own, 'live')).toContainText('Got it');
  const next = await call<{ attempt: string }>(hub, `/_e2e/turn?step=start&bot=engineering-manager&text=${encodeURIComponent('Checking the board')}`, 'POST');
  await expect(tid(own, 'live')).toContainText('Checking the board');
  await call(hub, `/_e2e/turn?step=done&attempt=${next.attempt}&text=${encodeURIComponent('Friday, on the board.')}`, 'POST');
  await expect(kind(own, 'message').filter({ hasText: 'Friday, on the board.' })).toBeVisible();
  await expect(tid(own, 'live')).toHaveCount(0);

  // a run that ends with no reply leaves one line that says so
  await say.fill('And the budget?');
  await say.press('Enter');
  await expect(tid(own, 'live')).toContainText('Got it');
  const quiet = await call<{ attempt: string }>(hub, '/_e2e/turn?step=start&bot=engineering-manager&text=', 'POST');
  await call(hub, `/_e2e/turn?step=done&attempt=${quiet.attempt}&text=`, 'POST');
  await expect(own.getByText(/finished without replying/)).toBeVisible();
  await expect(tid(own, 'live')).toHaveCount(0);
  clean(dm);
});

test('Listening: a watch with 250 matches shows 100 of 250; Show more reads on, a page at a time, to all 250 and is gone', async ({ browser, hub }) => {
  const { id } = await call<{ id: string }>(hub, '/_e2e/listening?count=250', 'POST');
  const page = await open(browser, hub, `/company/listening?watch=${encodeURIComponent(id)}`);
  const cursors: (string | null)[] = [];
  page.on('request', (r) => {
    const url = new URL(r.url());
    if (url.pathname === '/api/v2/listening/items') cursors.push(url.searchParams.get('cursor'));
  });
  const more = page.getByRole('button', { name: 'Show more' });
  await expect(page.getByText('Showing 100 of 250')).toBeVisible();
  await more.click();
  await expect(page.getByText('Showing 200 of 250')).toBeVisible();
  await more.click();
  await expect(page.getByText('Showing 250 of 250')).toBeVisible();
  await expect(more).toHaveCount(0);
  // the two later pages were read by two cursors, each the one the page before gave
  expect(new Set(cursors.filter(Boolean)).size).toBe(2);
  const shown = await sql<{ n: number }>(hub, `SELECT COUNT(*) AS n FROM listening_items WHERE automation_id='${id}'`);
  expect(shown[0]?.n).toBe(250);
  clean(page);
});

test('a thread: send a message; archive a mail row', async ({ browser, hub }) => {
  const page = await open(browser, hub, `/threads/${hub.facts.thread}`);
  const box = page.getByRole('textbox', { name: 'Message Omar' });
  await box.fill('The launch note is in Plan.');
  await box.press('Enter');
  await expect(kind(page, 'message').filter({ hasText: 'The launch note is in Plan.' })).toBeVisible();
  await expect
    .poll(async () => (await sql(hub, `SELECT COUNT(*) AS n FROM messages WHERE body='The launch note is in Plan.'`))[0]?.n)
    .toBe(1);

  // every mail call and every change to the rows, printed if the archived row stays (or comes back)
  const t0 = Date.now();
  const trace: string[] = [];
  const at = () => `${String(Date.now() - t0).padStart(6)}ms`;
  page.on('request', (r) => r.url().includes('/api/v2/') && trace.push(`${at()} > ${r.method()} ${new URL(r.url()).pathname}${new URL(r.url()).search}`));
  page.on('response', async (r) => {
    const u = new URL(r.url());
    if (!u.pathname.startsWith('/api/v2/')) return;
    let note = '';
    if (u.pathname.endsWith('/mail/messages')) note = ` ${(await r.text().catch(() => '')).match(/"subject":"[^"]*"/g)?.join(',') ?? ''}`;
    trace.push(`${at()} < ${r.status()} ${r.request().method()} ${u.pathname}${u.search}${note}`);
  });
  page.on('framenavigated', (f) => f === page.mainFrame() && trace.push(`${at()} nav ${f.url()}`));
  page.on('console', (m) => trace.push(`${at()} console.${m.type()} ${m.text().slice(0, 200)}`));
  await page.exposeFunction('__traceRows', (s: string) => trace.push(`${at()} rows ${s}`));
  await page.goto(`${hub.url}/threads/mail?box=${encodeURIComponent(hub.facts.mail.mailbox)}`);
  await page.evaluate(() => {
    const say = (window as unknown as { __traceRows: (s: string) => void }).__traceRows;
    let last = '';
    new MutationObserver(() => {
      const now = [...document.querySelectorAll('[data-target^="letter:"]')].map((a) => a.getAttribute('title') ?? '').join(' | ') + ` @ ${location.search}`;
      if (now !== last) say((last = now));
    }).observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['href', 'title'] });
  });
  const row = kind(page, 'letter').filter({ hasText: 'Order 1042 shipped' });
  await row.click();
  trace.push(`${at()} clicked row`);
  await page.getByRole('main', { name: 'Mail' }).getByRole('button', { name: 'Archive', exact: true }).click();
  trace.push(`${at()} clicked Archive`);
  try {
    await expect(row).toHaveCount(0);
    // the list read again (as the write does, and a reload): the archived mail is out of the inbox, not only hidden
    await page.reload();
    await expect(kind(page, 'letter').first()).toBeVisible();
    await expect(row).toHaveCount(0);
  } catch (e) {
    console.log(`TRACE archive-a-mail-row\n${trace.join('\n')}`);
    throw e;
  }
  const inbox = await api<{ messages: { msg_id: string; labels: string[] }[] }>(hub, `mail/messages?mailbox=${hub.facts.mail.mailbox}`);
  expect(inbox.messages.find((m) => m.msg_id === 'm-1')?.labels ?? []).not.toContain('INBOX');
  clean(page);
});

test("the desk counts the Inbox without reading its cards, at most once a second; a mention and a person's DM both ask Dana", async ({ browser, hub }) => {
  // Omar writes as a teammate does: a thread that @s Dana, and a line in his DM with her.
  const asOmar = async (path: string, body: unknown) => {
    const r = await fetch(`${hub.url}/api/v2/${path}`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${hub.tokens.omar}`, 'Idempotency-Key': `e2e-${path}-${Math.random()}`, 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    expect(r.ok, `POST ${path}: ${r.status}`).toBe(true);
    return (await r.json()) as { id: string };
  };
  const page = await open(browser, hub, '/tasks');
  const reads: { path: string; at: number }[] = [];
  page.on('request', (r) => {
    const path = new URL(r.url()).pathname;
    if (path === '/api/v2/inbox' || path.startsWith('/api/v2/inbox/')) reads.push({ path, at: Date.now() });
  });
  await page.reload();
  await expect.poll(() => reads.filter((r) => r.path.endsWith('/count')).length).toBeGreaterThan(0);
  // the count is the row's accessible name ("Inbox, 3"): what a screen reader says is what is checked
  const badge = target(page, 'nav:inbox').getByRole('button');
  await expect(badge).toBeVisible();
  const before = (await api<{ main: number }>(hub, 'inbox/count')).main;
  await expect(badge).toHaveAccessibleName(`Inbox, ${before}`);

  // With the desk open, both land: the count in the menu follows them without a reload.
  const room = await asOmar('threads', { title: 'Launch copy', audience: 'members', members: ['human:dana', 'human:priya'] });
  await asOmar(`threads/${room.id}/messages`, { text: '@dana can you sign off the launch copy?' });
  await asOmar(`threads/${hub.facts.thread}/messages`, { text: 'Lunch at one?' });
  await expect(badge).toHaveAccessibleName(`Inbox, ${before + 2}`, { timeout: 15_000 });

  // The desk reads the count again on new messages, without fetching the cards. The burst starts from idle: no read
  // for longer than the throttle gap, so a trailing read left over from the count above cannot pass for one of its own.
  await expect.poll(() => Date.now() - Math.max(...reads.map((r) => r.at)), { timeout: 15_000 }).toBeGreaterThan(4_500);
  const from = Date.now();
  for (let i = 0; i < 10; i++) await asOmar(`threads/${room.id}/messages`, { text: `Note ${i}` });
  await expect.poll(() => reads.filter((r) => r.at > from).length, { timeout: 15_000 }).toBeGreaterThan(0);
  // Wait until no Inbox read has gone out for longer than its throttle gap (HEAVY_GAP_MS, 4 s, in src/live/patch.ts),
  // so a trailing read the gap held back has gone out before the check.
  await expect.poll(() => Date.now() - Math.max(...reads.map((r) => r.at)), { timeout: 15_000 }).toBeGreaterThan(4_500);
  expect(reads.filter((r) => !r.path.endsWith('/count')), 'no read of the cards').toEqual([]);
  const counts = reads.map((r) => r.at).filter((at) => at > from);
  for (let i = 1; i < counts.length; i++) expect(counts[i]! - counts[i - 1]!, 'a second between count reads').toBeGreaterThanOrEqual(900);

  // The quick read can keep an email approval at the front of the full deck. Filter the queue to the two thread asks.
  await badge.click();
  const inbox = page.getByRole('main', { name: 'Inbox', exact: true });
  await inbox.getByRole('tab', { name: 'Threads', exact: true }).click();
  const card = inbox.getByRole('article');
  const heading = card.getByRole('heading', { level: 2 });
  await expect(heading).toHaveText(/^(Omar|Launch copy)$/);
  const firstIsDm = (await heading.textContent()) === 'Omar';
  await expect(card.getByText(firstIsDm ? 'Lunch at one?' : '@dana can you sign off the launch copy?')).toBeVisible();
  await inbox.getByRole('button', { name: 'Next' }).click();
  await expect(heading).toHaveText(firstIsDm ? 'Launch copy' : 'Omar');
  await expect(card.getByText(firstIsDm ? '@dana can you sign off the launch copy?' : 'Lunch at one?')).toBeVisible();
  await page.goto(`${hub.url}/inbox?lane=threads`);
  await expect(inbox.getByRole('link', { name: /Launch copy/ }).getByRole('img', { name: 'Asks you' })).toBeVisible();
  clean(page);
});

test('phone settings: Add keeps its place while loading and opens the person, agent and computer forms', async ({ browser, hub }) => {
  let releaseAccess!: () => void;
  const access = new Promise<void>((resolve) => (releaseAccess = resolve));
  const page = await open(browser, hub, '/settings/people', {
    ...PHONE,
    prep: async (context) => {
      await context.route('**/api/v2/access', async (route) => {
        await access;
        await route.continue();
      });
    },
  });
  const head = page.locator('.set-page .pk-head');
  const person = head.getByText('Add person', { exact: true });
  const title = head.getByRole('heading', { name: 'Settings' });
  let waitingBox;
  let waitingTitle;
  try {
    await expect(page.locator('html')).toHaveAttribute('data-layout', 'cards');
    await expect(person).toHaveCSS('visibility', 'hidden');
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    waitingBox = await person.evaluate((button) => button.getBoundingClientRect().toJSON());
    waitingTitle = await title.boundingBox();
  } finally {
    releaseAccess();
  }
  const addPerson = head.getByRole('button', { name: 'Add person', exact: true });
  await expect(addPerson).toBeVisible();
  expect(await addPerson.evaluate((button) => button.getBoundingClientRect().toJSON())).toEqual(waitingBox);
  expect(await title.boundingBox()).toEqual(waitingTitle);
  await addPerson.tap();
  await expect(page.getByRole('dialog', { name: 'Add a person' }).getByRole('textbox', { name: 'Email' })).toBeVisible();

  await page.goto(`${hub.url}/settings/agents`);
  await head.getByRole('button', { name: 'Add agent', exact: true }).tap();
  await page.getByRole('dialog', { name: 'Add teammate' }).getByRole('button', { name: 'New agent' }).tap();
  await expect(page.getByRole('dialog', { name: 'New agent' }).getByRole('textbox', { name: 'Name' })).toBeVisible();

  await page.goto(`${hub.url}/settings/computers`);
  await head.getByRole('button', { name: 'Add computer', exact: true }).tap();
  await expect(page.getByRole('dialog', { name: 'Add a computer' }).getByRole('button', { name: 'Get code' })).toBeVisible();
  clean(page);
});

test('settings: change the model a new agent uses; add a Cloud agent', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/settings/agents');
  const pick = page.locator('[data-target="setting:default-model"]').getByRole('combobox');
  await pick.click();
  const option = page.getByRole('option').filter({ hasNotText: /^$/ }).nth(1);
  const label = (await option.innerText()).trim();
  await option.click();
  await expect(pick).toContainText(label);
  await expect.poll(async () => (await api<{ default: { model: string } }>(hub, 'providers')).default.model).not.toBe('');

  await target(page, 'team:add').click();
  await page.locator('[data-target="team:cloud"]').click();
  await page.locator('[data-target="cloud:claude"]').getByRole('button', { name: 'Add' }).click();
  await expect
    .poll(async () => (await sql<{ n: number }>(hub, `SELECT COUNT(*) AS n FROM bots WHERE slug='claude-code'`))[0]?.n)
    .toBeGreaterThan(0);
  clean(page);
});

test('settings: change member permissions, computer turns and an agent fallback from a phone', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/settings/general', PHONE);
  const search = async (q: string, name: string | RegExp) => {
    if (!page.url().endsWith('/settings/general')) await page.goto(`${hub.url}/settings/general`);
    await page.getByRole('textbox', { name: 'Search settings' }).fill(q);
    await page.getByRole('link', { name, exact: true }).first().click();
  };
  const fits = async (element: Locator) => {
    await expect(element).toBeVisible();
    expect(await element.evaluate((el) => {
      const { left, right } = el.getBoundingClientRect();
      return left >= 0 && right <= window.innerWidth && el.scrollWidth <= el.clientWidth;
    })).toBe(true);
  };
  const choose = async (label: string, option: string) => {
    await page.getByRole('combobox', { name: label, exact: true }).click();
    await page.getByRole('option', { name: option, exact: true }).click();
  };

  await search('add people', /^Can add people · Priya$/);
  for (const setting of ['member-create-agents', 'member-add-people']) {
    const line = target(page, `setting:${setting}`);
    const control = line.getByRole('switch');
    await fits(line);
    const before = await control.getAttribute('aria-checked');
    await control.click();
    await expect(control).toHaveAttribute('aria-checked', before === 'true' ? 'false' : 'true');
    await page.reload();
    await expect(control).toHaveAttribute('aria-checked', before === 'true' ? 'false' : 'true');
  }

  await search('turns at once', /^Turns at once ·/);
  const limit = page.getByRole('combobox', { name: 'Turns at once', exact: true });
  await fits(target(page, 'setting:computer-turn-limit'));
  const turnLimitWrites: unknown[] = [];
  page.on('request', (request) => {
    if (request.method() === 'POST' && request.url().endsWith('/turns-at-once')) turnLimitWrites.push(request.postDataJSON());
  });
  await choose('Turns at once', 'Set a limit');
  const dialog = page.getByRole('dialog', { name: 'Turns at once' });
  await dialog.getByRole('spinbutton', { name: 'Limit' }).fill('257');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog.getByText('Enter 1 to 256')).toBeVisible();
  expect(turnLimitWrites).toEqual([]);
  await dialog.getByRole('spinbutton', { name: 'Limit' }).fill('256');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(limit).toHaveText('256');
  await choose('Turns at once', 'Pause');
  const confirm = page.getByRole('alertdialog', { name: 'Pause this computer?' });
  await expect(confirm.getByText(/Running turns finish.*including turns started by a person’s message/)).toBeVisible();
  await confirm.getByRole('button', { name: 'Pause' }).click();
  await expect(limit).toHaveText('Paused');
  await page.reload();
  await expect(limit).toHaveText('Paused');
  await choose('Turns at once', 'Automatic');
  await expect(limit).toHaveText(/Automatic \(\d+\)/);
  expect(turnLimitWrites).toEqual([{ turns_at_once: 256 }, { turns_at_once: 0 }, { turns_at_once: null }]);

  const agent = await api<{ display_name: string }>(hub, 'bots/engineering-manager');
  await search('fallback', `Fallback model · ${agent.display_name}`);
  const fallback = page.getByRole('combobox', { name: 'Fallback model', exact: true });
  await fits(target(page, 'setting:fallback-model'));
  await choose('Fallback model', 'Choose a model');
  // The closing choice sheet has the same accessible name as the model picker.
  const picker = page.getByRole('dialog', { name: 'Fallback model', exact: true })
    .filter({ has: page.getByRole('button', { name: 'Apply', exact: true }) });
  await fits(picker);
  const firstModel = picker.getByRole('radio').first();
  await expect(firstModel).toBeVisible();
  await firstModel.click();
  await picker.getByRole('button', { name: 'Apply' }).click();
  await expect.poll(async () => (await api<{ fallback: { model: string } | null }>(hub, 'bots/engineering-manager')).fallback?.model).toBeTruthy();
  await page.reload();
  await expect(fallback).not.toHaveText('Automatic');
  await choose('Fallback model', 'Automatic');
  await expect(fallback).toHaveText('Automatic');
  await expect(page.getByText('Tico picks another provider that is signed in.')).toBeVisible();
  clean(page);
});

test('settings: Remove lists the plan, its bot and the report that move; Restore moves the report back and names the bot', async ({ browser, hub }) => {
  // Priya connects a Claude plan the Engineering Lead runs on, and Omar reports to her.
  const plan = await fetch(`${hub.url}/api/v2/model-subscriptions`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${hub.tokens.priya}`, 'Content-Type': 'application/json', 'Idempotency-Key': `e2e-plan-${Date.now()}` },
    body: JSON.stringify({ kind: 'claude_token', secret: `sk-ant-oat01-${'a'.repeat(24)}`, name: "Priya's Claude" }),
  });
  expect(plan.ok, `add a plan: ${plan.status}`).toBe(true);
  const { id } = (await plan.json()) as { id: string };
  const lead = await fetch(`${hub.url}/api/v2/bots/engineering-manager/subscriptions`, {
    method: 'PUT',
    headers: { Authorization: `Bearer ${hub.tokens.dana}`, 'Content-Type': 'application/json', 'Idempotency-Key': `e2e-pick-${Date.now()}` },
    body: JSON.stringify({ subscriptions: { claude: { kind: 'plan', subscription_id: id } } }),
  });
  expect(lead.ok, `set the lead to it: ${lead.status}`).toBe(true);
  await post(hub, 'humans/omar', { reports_to: 'priya' });

  const page = await open(browser, hub, '/settings/people?open=priya', DESKTOP);
  await target(page, 'person-remove:priya').click();
  const dialog = page.getByRole('alertdialog', { name: 'Remove Priya?' });
  const list = dialog.getByTestId('leaving');
  await expect(list).toContainText("Priya's Claude");
  await expect(list.getByRole('link')).toHaveCount(1);
  await expect(list).toContainText('1 report moves to Dana: Omar.');
  const press = dialog.getByRole('button', { name: "Remove, and stop 1 agent's model" });
  await expect(press).toBeEnabled();
  // the dialog alone changed nothing: the plan is still there
  expect(await sql<{ n: number }>(hub, `SELECT COUNT(*) AS n FROM model_subscriptions WHERE id='${id}'`)).toEqual([{ n: 1 }]);
  await press.click();
  await expect.poll(async () => (await sql<{ n: number }>(hub, `SELECT COUNT(*) AS n FROM model_subscriptions WHERE id='${id}'`))[0]?.n).toBe(0);
  const left = page.locator('[data-target="setting:left"]');
  await left.getByRole('button', { expanded: false }).first().click();
  await left.getByRole('button', { name: 'Restore' }).click();
  const said = page.getByText(/Priya is back\./);
  await expect(said).toContainText('1 report moved back: Omar.');
  await expect(said).toContainText("Their Priya's Claude was removed");
  clean(page);
});

test("a read that failed says why in the page's one line; a restart has no Try again (it is read again by itself)", async ({ browser, hub }) => {
  const page = await open(browser, hub, '/tasks');
  await expect(anyTitle(page)).toBeVisible();
  // Tico restarting: Usage's reads answer 503 starting (said not to wait, so the page shows it at once)
  const starting = JSON.stringify({ error: { code: 'starting', detail: 'Tico is starting', retryable: false } });
  await page.route('**/api/v2/usage?**', (r) => r.fulfill({ status: 503, contentType: 'application/problem+json', body: starting }));
  await page.goto(`${hub.url}/company/usage`);
  await expect(title(page, '/company/usage')).toHaveText('Usage');
  await expect(page.getByRole('heading', { name: "Usage didn't load · server restarting" })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Try again' })).toHaveCount(0);
  expect(page.problems.filter((p) => p !== '503 GET /api/v2/usage')).toEqual([]);
});

test("Health: a check that can't tell sits under Needs a look, and the page never says every part is fine", async ({ browser, hub }) => {
  // The server's answer counts unknown checks apart from attention (backend/health.py).
  const real = await api<{ attention: number; unknown: number }>(hub, 'health');
  expect(typeof real.unknown).toBe('number');
  expect(typeof real.attention).toBe('number');
  const page = await open(browser, hub, '/tasks');
  await expect(anyTitle(page)).toBeVisible();
  // One check that could not read its data, the rest Fine
  const health = {
    checked: new Date().toISOString(),
    attention: 0,
    unknown: 1,
    checks: [
      { id: 'slack', label: 'Slack', status: 'unknown', summary: 'The Slack service has not reported since 14:02 UTC. Is it running?' },
      { id: 'backups', label: 'Backups', status: 'ok', summary: 'Copied to S3.' },
      { id: 'claimed_oks', label: "OK'd sends", status: 'ok', summary: "Nothing OK'd waits to be sent." },
    ],
  };
  await page.route('**/api/v2/health', (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(health) }));
  await page.goto(`${hub.url}/settings/health`);
  const look = page.getByRole('region', { name: 'Needs a look' });
  await expect(look.getByTitle('Slack')).toContainText("Can't tell");
  await expect(page.getByRole('region', { name: 'Fine' }).getByTitle("OK'd sends")).toBeVisible();
  await expect(page.getByText('Every part is fine')).toHaveCount(0);
  await page.screenshot({ path: test.info().outputPath('health-cant-tell-1440.png') });
  clean(page);
});

test("Health: a check's reason and fix stay whole inside its card at every width, even naming a 100-character computer", async ({ browser, hub }) => {
  // A computer's name may be 100 characters with no space (backend/models.py RunnerLabel); Health puts it in the
  // Turns reason and in its fix. The page's own health answer is replaced so the row is the same on every hub.
  const computer = `ci-${'x'.repeat(97)}`;
  const health = {
    checked: new Date().toISOString(),
    attention: 3,
    checks: [
      { id: 'turns', label: 'Turns', status: 'bad', summary: `Since 09:12, checkout is on ${computer}`, fixes: [{ label: `Open ${computer}`, href: '#/bot/alpha/computer' }] },
      { id: 'models', label: 'Models', status: 'bad', summary: 'Sign-in rejected', fixes: [{ label: 'Open Keys', href: '#/tools/keys?show=credentials' }, { label: 'Open Shared cloud machine', href: '#/bot/alpha/computer' }] },
      { id: 'queue', label: 'Queued work ready', status: 'warn', summary: 'Task waiting for an owner to assign a computer before it can run' },
      { id: 'db', label: 'Database', status: 'ok', summary: 'Answers in 12 ms' },
    ],
    stuck: [],
  };
  for (const [name, options] of [
    ['1024', { viewport: { width: 1024, height: 800 } }],
    ['1280', { viewport: { width: 1280, height: 800 } }],
    ['1920', { viewport: { width: 1920, height: 1000 } }],
    ['phone', PHONE],
  ] as const) {
    const page = await open(browser, hub, '/tasks', options);
    await page.route('**/api/v2/health', (r) => r.fulfill({ json: health }));
    await page.goto(`${hub.url}/settings/health`);
    for (const check of ['turns', 'models', 'queue']) {
      const row = target(page, `check:${check}`);
      if (check !== 'queue') await expect(row.locator('.hl-act > *').first()).toBeVisible();
      const box = await row.evaluate((el) => {
        const title = el.querySelector('.row-title')!;
        const sub = el.querySelector('.row-sub')!;
        const card = el.closest('section') ?? el.parentElement!;
        const s = sub.getBoundingClientRect();
        const els = [...el.querySelectorAll('.hl-act > *')];
        const fixes = els.map((f) => f.getBoundingClientRect());
        return {
          titleClipped: title.scrollWidth > title.clientWidth + 1,
          clipped: sub.scrollWidth > sub.clientWidth + 1,
          // a fix capped at its row's width could still spill its label past its own box
          fixSpills: els.some((f) => f.scrollWidth > f.clientWidth + 1),
          right: Math.max(el.getBoundingClientRect().right, s.right, ...fixes.map((f) => f.right)),
          edge: Math.min(card.getBoundingClientRect().right, el.getBoundingClientRect().right),
          fixesBelow: fixes.every((f) => f.top >= s.bottom - 1),
        };
      });
      expect(box.titleClipped, `${name} ${check}: the check name is cut`).toBe(false);
      expect(box.clipped, `${name} ${check}: the reason is cut`).toBe(false);
      expect(box.fixSpills, `${name} ${check}: a fix's label runs past its button`).toBe(false);
      expect(box.right, `${name} ${check}: the row or its fix runs past its card`).toBeLessThanOrEqual(box.edge + 1);
      expect(box.fixesBelow, `${name} ${check}: a fix shares the reason's line`).toBe(true);
    }
    clean(page);
    await page.context().close();
  }
});

test("An agent's Tools: Remove never covers the uses count, and each tool's parts stay inside its row", async ({ browser, hub }) => {
  // The page's own tools answer is replaced: a long note, a very long name, no uses, and one never listed (no Remove).
  const tool = (slug: string, name: string, note: string, access: string, uses: number, listed = true) => ({ slug, name, note, access, uses, listed, origin: 'vendor', category: '', last_used_at: null, built: false });
  const note = 'Reads each campaign and drafts the weekly spend report for the marketing lead to check';
  const tools = [
    tool('ads', 'Example ads', note, 'proxy', 128),
    tool('long', 'A made-up tool with a very long name that can never fit in one narrow sidebar column', note, 'key', 12),
    tool('unused', 'Plain tool', note, 'none', 0),
    tool('used', 'Churn report', '', 'proxy', 3, false),
  ];
  for (const width of [1024, 1280]) {
    const page = await open(browser, hub, '/tasks', { viewport: { width, height: 800 } });
    await page.route(/\/bots\/[^/]+\/tool-guides(\?|$)/, (r) => r.fulfill({ json: { bot: 'x', tool_guides: tools, next: null } }));
    await page.goto(`${hub.url}/team/engineering-manager`);
    for (const t of tools) {
      const row = page.locator(`[data-target^="tool:"][data-target$=":${t.slug}"]`);
      await expect(row).toBeVisible();
      await expect(row.getByRole('button')).toHaveCount(t.listed ? 1 : 0);
      const at = await row.evaluate((el) => {
        const box = el.getBoundingClientRect();
        // left to right as drawn: the name, the note, the access mark, Remove, the count's own digits
        const digits = document.createRange();
        digits.selectNodeContents(el.querySelector('[title="Uses in 30 days"]')!);
        const parts = [el.querySelector('a'), el.querySelector('.row-ctx'), el.querySelector('.tool-access'), el.querySelector('button'), digits]
          .map((p) => p?.getBoundingClientRect())
          .filter((r) => !!r && r.width > 0)
          .map((r) => ({ left: r!.left, right: r!.right, height: r!.height }));
        return { left: box.left, right: box.right, height: box.height, parts };
      });
      const say = `${width} ${t.slug}`;
      expect(at.parts[0]!.left, `${say}: the name starts before its row`).toBeGreaterThanOrEqual(at.left);
      at.parts.forEach((p, i) => {
        expect(p.right, `${say}: part ${i} runs into the next one or past the row`).toBeLessThanOrEqual((at.parts[i + 1]?.left ?? at.right) + 0.5);
        expect(p.height, `${say}: part ${i} is taller than its row`).toBeLessThanOrEqual(at.height);
      });
    }
    clean(page);
    await page.context().close();
  }
});

test('phone: a case shows its page while it loads; Review in Comments opens the email with its Approve button', async ({ browser, hub }) => {
  const { subject, number } = hub.facts.mail;
  const page = await open(browser, hub, '/tasks', PHONE);
  const href = taskLink(number);
  // the task's reads held until it is seen loading: its page's column shows, never a blank sheet
  let release = () => {};
  const held = new Promise<void>((go) => (release = go));
  await page.route('**/api/v2/tasks/**', async (r) => {
    await held;
    await r.continue();
  });
  await page.goto(`${hub.url}${href}`);
  const over = modal(page);
  await expect(tid(over, 'task-page')).toBeVisible();
  const email = preview(page);
  await expect(email).toHaveCount(0);
  release();
  const chat = comments(over);
  await expect(chat).toBeVisible();
  await expect(approveEmail(over)).toHaveCount(0);
  await kind(chat, 'task-review').getByRole('button').tap();
  await expect(subjectOf(email)).toHaveText(subject);
  await expect(approveEmail(email)).toBeEnabled();
  // the layer the email opened in, over the task: its own Close
  await layers(page).filter({ has: email }).getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(email).toHaveCount(0);
  await expect(chat).toBeVisible();
  clean(page);
});

test('phone: a reviewer can attach a screenshot and retrieve it from the change request', async ({ browser, hub }) => {
  const at = taskLink(hub.facts.mail.number);
  const page = await open(browser, hub, at, PHONE);
  const chat = comments(modal(page));
  await kind(chat, 'task-review').getByRole('button').tap();
  const card = kind(preview(page), 'task-answer');
  await card.getByRole('button', { name: 'Request changes' }).tap();
  const png = await page.screenshot({ animations: 'disabled' });
  const picking = page.waitForEvent('filechooser');
  await card.getByRole('button', { name: 'Attach a file' }).tap();
  await (await picking).setFiles({ name: 'heading.png', mimeType: 'image/png', buffer: png });
  await card.getByRole('textbox').fill('Please fix the heading.');
  const sent = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().endsWith('/answer'));
  await card.getByRole('button', { name: 'Send', exact: true }).tap();
  expect((await sent).ok()).toBeTruthy();
  await page.goto(hub.url + at);
  const link = chat.getByRole('link', { name: 'heading.png' });
  await expect(link).toBeVisible();
  const download = await page.request.get(new URL((await link.getAttribute('href'))!, hub.url).href);
  expect(download.ok()).toBeTruthy();
  expect((await download.body()).equals(png)).toBe(true);
  clean(page);
});

test('phone: a task opens full screen over its board; its list pulls up from the bottom; Back or Close returns to the board', async ({ browser, hub }) => {
  const [draft, date] = hub.facts.board.tasks;
  const page = await open(browser, hub, '/tasks/launch?view=list', PHONE);
  const board = `${hub.url}/tasks/launch?view=list`;
  await target(page, `task:${draft!.number}`).tap();
  const over = modal(page, draft!.title);
  await expect(over).toBeVisible();
  expect(searchOf(page)).toMatchObject({ view: 'list', task: String(draft!.number), list: 'launch' });
  const commentsTab = over.getByRole('tab', { name: 'Comments', exact: true });
  const detailsTab = over.getByRole('tab', { name: 'Details', exact: true });
  await expect(commentsTab).toHaveAttribute('aria-selected', 'true');
  await expect(comments(over)).toBeVisible();
  await expect(tid(over, 'task-page')).toBeHidden();
  // its fields at 16px or more: iOS zooms the page into a smaller one when it is typed in
  const fields = comments(over).locator('input:not([type=file]), textarea, [contenteditable="true"]');
  // Comments is picked as soon as the task arrives, and its thread loads after: wait for the editor to mount
  await expect(fields.first()).toBeVisible();
  const sizes = await fields.evaluateAll((els) => els.map((e) => parseFloat(getComputedStyle(e).fontSize)));
  expect(sizes.length).toBeGreaterThan(0);
  expect(Math.min(...sizes)).toBeGreaterThanOrEqual(16);
  await detailsTab.tap();
  await expect(detailsTab).toHaveAttribute('aria-selected', 'true');
  await expect(tid(over, 'task-page')).toBeVisible();
  await expect(comments(over)).toBeHidden();
  // the board's list pulls up from the bottom; another task from it opens in place
  const list = taskList(over);
  await expect(list).toBeHidden();
  await tid(over, 'task-list-open').tap();
  await expect(list).toBeVisible();
  await target(list, `task:${date!.number}`).tap();
  const next = modal(page, date!.title);
  await expect(next).toBeVisible();
  // the list under the task now open: drawn, and down again
  const nextList = taskList(next);
  await expect(nextList).toHaveCount(1);
  await expect(nextList).toBeHidden();
  // one Back closes it, however many tasks were opened in it
  await page.goBack();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);
  await expect(target(page, `task:${draft!.number}`)).toBeVisible();
  await target(page, `task:${date!.number}`).tap();
  await modal(page, date!.title).getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(layers(page)).toHaveCount(0);
  await expect(page).toHaveURL(board);
  clean(page);
});

test("phone: an agent's main chat shows waiting approvals inline and never pins a dock over the composer", async ({ browser, hub }) => {
  const page = await open(browser, hub, '/team/engineering-manager', PHONE);
  const card = page.locator('a[data-target^="approval:"]');
  await expect(card).toBeVisible();
  await expect(kind(page, 'chat-approval')).toHaveCount(0);
  clean(page);
});

test('Library: an app page opens from Files and Back returns to the Pages filter', async ({ browser, hub }) => {
  // the shape of an agent's library page (a Creative Library): an app that reads files and keeps notes in its store
  const text =
    '<!doctype html><html><head><title>Creative library</title></head><body><h1>Creative library</h1>' +
    '<p>Winners first, then the tired ones.</p></body></html>';
  const { page: made } = await post<{ page: { file_id: string } }>(hub, 'pages', { name: 'creative-library.html', title: 'Creative library', text, app: 'reads=files,store' });
  const listPath = '/library/files?kind=page';
  const page = await open(browser, hub, listPath);
  const row = page.getByRole('main', { name: 'Files' }).getByRole('link', { name: /^Creative library\b/ });
  await expect(row).toBeVisible();
  await row.click();
  await expect(page).toHaveURL(`${hub.url}${listPath}&file=${encodeURIComponent(made.file_id)}`);
  // the page itself, framed: visible and carrying its own heading in the scriptless sandboxed srcdoc
  // (avoiding frameLocator here, since Playwright evaluating inside a scriptless srcdoc logs Chromium's blocked-script console error)
  const frame = page.locator('iframe[title="Creative library"]');
  await expect(frame).toBeVisible();
  await expect(frame).toHaveAttribute('srcdoc', /<h1>Creative library<\/h1>/);
  await page.goBack();
  await expect(page).toHaveURL(`${hub.url}${listPath}`);
  await expect(row).toBeVisible();
  clean(page);
});

test('a side panel opens at its top, not where the one before it was left; Back finds that one where it was', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/company/routines', { viewport: { width: 1280, height: 420 } });
  const opened = (name: string) => page.getByRole('complementary', { name });
  const place = (name: string) => opened(name).locator('.rail-body').evaluate((e) => e.scrollTop);
  await page.getByText('Morning message', { exact: true }).click();
  await expect(opened('Morning message')).toBeVisible();
  await opened('Morning message').locator('.rail-body').hover();
  await page.mouse.wheel(0, 150);
  await expect.poll(() => place('Morning message')).toBe(150);
  await page.getByText('System jobs', { exact: true }).click();
  await expect(opened('System jobs')).toBeVisible();
  await page.waitForTimeout(300);
  expect(await place('System jobs')).toBe(0);
  await page.goBack();
  await expect.poll(() => place('Morning message')).toBe(150);
  clean(page);
});

test('startup: parked Tico defers chat reads, and the board answers 304 to its own tag', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/tasks');
  const assistant = target(page, 'nav:assistant');
  const tico = target(page, 'sheet:tico');
  await expect(anyTitle(page)).toBeVisible();

  const reads: URL[] = [];
  const settings = `${hub.url}/settings/general`;
  const settingsReads: URL[] = [];
  page.on('request', (r) => {
    const url = new URL(r.url());
    if (r.method() !== 'GET' || !url.pathname.startsWith('/api/')) return;
    reads.push(url);
    if (r.headers().referer === settings) settingsReads.push(url);
  });
  const at = (path: string) => reads.filter((u) => u.pathname === path);
  await page.reload();
  await expect(anyTitle(page)).toBeVisible();
  await expect(assistant.getByRole('button')).toBeVisible();
  await expect(tico).toBeHidden();
  // Tasks has the whole stage: Tico's column kept but hidden, the dock's Assistant row marked parked
  await expect(tico).toHaveAttribute('hidden', '');
  await expect(assistant).toHaveClass(/\bis-parked\b/);
  await expect.poll(() => at('/api/v2/assistant/threads').length).toBeGreaterThan(0);
  await expect.poll(() => at('/api/v2/events').length).toBeGreaterThan(0);
  for (const path of ['/api/v2/threads', '/api/v2/assistant', '/api/v2/assistant/feed']) {
    expect(at(path).map(String), `${path} waits until its view opens`).toEqual([]);
  }
  // Tico's thread history is its chat's to read: parked, no part of the shell reads it (tico/Chips useAnswering)
  expect(reads.filter((u) => /^\/api\/v2\/threads\/[^/]+\/timeline$/.test(u.pathname)).map(String), 'no timeline read while Tico is parked').toEqual([]);

  const learned = `${hub.url}/learned`;
  await page.goto(learned);
  await expect(title(page, '/learned')).toHaveText('Learned');
  // every page has the whole stage: Tico stays parked on Learned too
  await expect(tico).toBeHidden();
  const { mail } = hub.facts;

  // A board's list: the app's own read again with the tag it got answers 304 with no body (backend/task_list_routes.py),
  // so a read the stream asks for again costs nothing while the list is unchanged.
  const listed = page.waitForResponse((r) => {
    const url = new URL(r.url());
    return r.request().method() === 'GET' && url.pathname === '/api/v2/tasks' && url.searchParams.get('pipeline') === hub.facts.board.pipeline && r.status() === 200;
  });
  await page.goto(`${hub.url}/tasks/${encodeURIComponent(hub.facts.board.pipeline)}`);
  const list = await listed;
  const tag = await list.headerValue('etag');
  expect(tag, `an ETag on ${list.url()}`).toBeTruthy();
  const again = await page.evaluate(
    async ([url, etag]) => (await fetch(url, { headers: { Accept: 'application/json', 'If-None-Match': etag }, credentials: 'same-origin', cache: 'no-store' })).status,
    [list.url(), tag!] as const,
  );
  expect(again, `GET ${new URL(list.url()).search} with its own tag`).toBe(304);
  await expect(page.getByText(hub.facts.board.tasks[0]!.title)).toBeVisible();

  // Settings has no Needs you list of its own.
  for (const pending of [mail, mail.next]) {
    await post(hub, `email/sends/${pending.send}/cancel`, {});
  }
  const count = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return response.request().headers().referer === settings && response.ok()
      && url.pathname === '/api/v2/needs-you' && url.searchParams.get('count') === 'true';
  });
  await page.goto(settings);
  expect(await (await count).json()).toMatchObject({ count: 0 });
  await expect(assistant.getByRole('button')).toBeVisible();
  await expect.poll(() => settingsReads.some((u) => u.pathname === '/api/v2/events')).toBe(true);
  expect(settingsReads.filter((u) => u.pathname === '/api/v2/needs-you' && u.searchParams.get('count') !== 'true').map(String)).toEqual([]);
  clean(page);
});

/* Long lists (task 3535): every task list runs on in its page's own scroll, with no "N more", and reads its next rows
   by itself as its end nears. A board reads fifty tasks a stage, then a stage's next rows 500 at a time; a tag reads 500
   at a time. Here those reads are asked for smaller pages, so a few hundred tasks make several pages. */
/** A stage's next rows and a tag's tasks, `limit` at a time; `reads` keeps each such read's address. */
const smallPages = (limit: number, reads: string[]) => async (context: BrowserContext) => {
  await context.route(/\/api\/v2\/(tasks\?|tags\/[^/?]+($|\?))/, (route) => {
    const url = new URL(route.request().url());
    const tasks = url.pathname === '/api/v2/tasks';
    if (tasks ? !url.searchParams.has('stage') || url.searchParams.get('limit') !== '500' : url.searchParams.has('limit')) return route.continue();
    if (tasks || url.searchParams.has('offset')) reads.push(url.pathname + url.search);
    url.searchParams.set('limit', String(limit));
    return route.continue({ url: url.toString() });
  });
};
/** Scrolls `scroller` down a screen at a time, gathering each of `rows` drawn on the way (by its `attr`: a long list
    draws only those near the screen), until it holds `n`: each one was reached. */
const reachEvery = async (scroller: Locator, rows: Locator, n: number, attr = 'title') => {
  const seen = new Set<string>();
  await expect
    .poll(
      async () => {
        for (const t of await rows.evaluateAll((els, a) => els.map((e) => e.getAttribute(a) ?? ''), attr)) seen.add(t);
        await scroller.evaluate((el) => el.scrollBy(0, el.clientHeight * 0.8));
        return seen.size;
      },
      { timeout: 60_000, intervals: [150] },
    )
    .toBe(n);
};
/** Nothing in `root` scrolls up and down by itself: a list runs on in its page's scroller, never a box of its own. */
const noInnerScroll = (root: Locator) =>
  root.evaluate((top) =>
    [...top.querySelectorAll('*')]
      .filter((el) => /auto|scroll/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight + 1)
      .map((el) => el.className),
  );
const MORE = /^\d+\+? more$|^More tasks$|^Show more$/;
/** How many open tasks a pipeline's stage holds, as the server counts them. */
const stageTotal = async (hub: Seeded, pipeline: string, stage: string) =>
  (await api<{ counts: { stage: Record<string, number> } }>(hub, `tasks?pipeline=${pipeline}&status=open&counts=stage&limit=1`)).counts.stage[stage] ?? 0;

test('long lists run on: a stage of 300 in List view and on a phone board and a tag, each next page read by scrolling', async ({ browser, hub }) => {
  await call(hub, `/_e2e/many?n=300&title=${encodeURIComponent('Long task')}&pipeline=launch`, 'POST');
  const { tag } = await post<{ tag: { id: string } }>(hub, 'tags', { key: 'bulk', label: 'bulk' });
  await call(hub, `/_e2e/many?n=30&title=${encodeURIComponent('Tagged task')}&label=bulk`, 'POST');
  const plan = await stageTotal(hub, 'launch', 'launch-plan');
  expect(plan).toBeGreaterThanOrEqual(300);
  const stagePageSize = 100;
  // The board response has no stage cursor. The first scroll read starts at the top of Plan and merges
  // with the initial board rows, so the stage requests page through the full count.
  const stageReads = Math.ceil(plan / stagePageSize);
  const ofPlan = (reads: string[]) => reads.filter((r) => r.includes('stage=launch-plan')).length;

  // A computer, List view: Plan runs on down the page in its body's scroll; its next rows come in as it nears the end.
  let reads: string[] = [];
  const list = await open(browser, hub, '/tasks/launch?view=list', { ...DESKTOP, prep: smallPages(stagePageSize, reads) });
  const body = list.locator('.pk-body');
  await expect(list.locator('[title="Long task 1"]').first()).toBeVisible();
  await expect(list.getByRole('button', { name: MORE })).toHaveCount(0);
  await reachEvery(body, list.locator('a.row.task[title]'), plan);
  expect(ofPlan(reads), "Plan's next rows, each read by scrolling").toBe(stageReads);
  await expect(list.getByRole('button', { name: MORE })).toHaveCount(0);
  expect(await noInnerScroll(body)).toEqual([]);
  // Plan's count is the stage's whole count, not what was read first
  await expect(list.getByRole('heading', { name: /Plan/ })).toContainText(String(plan));
  clean(list);
  await list.context().close();

  // A phone, Board view: the long column fills the screen down to the bar, and scrolling the board shows card after card.
  reads = [];
  const phone = await open(browser, hub, '/tasks/launch?view=board', { ...PHONE, prep: smallPages(stagePageSize, reads) });
  const board = phone.locator('.board');
  const col = phone.locator('.col[data-target="stage:launch-plan"]');
  // a phone's cards do not drag, so they carry no drag marker (`data-task`): count each card by its own link's target
  const cards = col.locator('a.card[data-target^="task:"]');
  await expect(cards.first()).toBeVisible();
  const [b, c, bar] = await Promise.all([board.boundingBox(), col.boundingBox(), phone.locator('.tabbar').boundingBox()]);
  expect(bar!.y - (b!.y + b!.height), 'the board reaches the bar').toBeLessThanOrEqual(1);
  expect(c!.y + c!.height, 'the column runs past the bottom of the board, with no empty room under it').toBeGreaterThan(b!.y + b!.height);
  await phone.screenshot({ path: test.info().outputPath('long-board-390.png') });
  expect(await noInnerScroll(board)).toEqual([]);
  await reachEvery(board, cards, plan, 'data-target');
  expect(ofPlan(reads)).toBe(stageReads);
  await expect(phone.getByRole('button', { name: MORE })).toHaveCount(0);
  clean(phone);
  await phone.context().close();

  // A tag's 30 tasks, read 20 at a time: all 30, the last 10 read by scrolling.
  reads = [];
  const tagged = await open(browser, hub, `/tags/${tag.id}`, { ...DESKTOP, prep: smallPages(20, reads) });
  await expect(tagged.locator('[title="Tagged task 1"]').first()).toBeVisible();
  await expect(tagged.getByRole('button', { name: MORE })).toHaveCount(0);
  await reachEvery(tagged.locator('.pk-body'), tagged.locator('a.row.task[title^="Tagged task "]'), 30);
  expect(reads.filter((r) => r.startsWith(`/api/v2/tags/${tag.id}`))).toHaveLength(1);
  clean(tagged);
  await tagged.context().close();
});

test('Home assigns work to the chosen agent and opens its chat', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/fleet');
  const fleet = page.getByRole('main', { name: 'Home' });
  await expect(fleet.getByRole('button', { name: 'Org', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(fleet.getByRole('button', { name: 'Graph', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(fleet.getByTestId('home-focus').getByRole('link', { name: /^Chat with Dana/i })).toBeVisible();
  await fleet.getByRole('button', { name: 'Table', exact: true }).click();
  const subject = 'Review the launch checklist';
  await fleet.getByRole('searchbox').fill('builder-openai');
  await fleet.getByRole('button', { name: 'Assign task to builder-openai' }).click();
  const form = page.getByRole('dialog', { name: 'New task' });
  await form.getByRole('textbox', { name: 'Title' }).fill(subject);
  await form.getByRole('button', { name: 'Add', exact: true }).click();
  await expect(form).toBeHidden();
  await expect(fleet.getByRole('link', { name: 'Chat with builder-openai' }).first()).toBeVisible();
  const saved = await api<{ tasks: { title: string; owner_id: string }[] }>(hub, 'tasks?status=open');
  expect(saved.tasks.filter((row) => row.title === subject).map((row) => row.owner_id)).toEqual(['bot:builder-openai']);
  await fleet.getByRole('link', { name: 'Chat with builder-openai' }).first().click();
  await expect(page.getByRole('dialog', { name: 'Teammate' })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(fleet).toBeVisible();
  await expect(fleet.getByRole('button', { name: 'Table', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(fleet.getByRole('searchbox')).toHaveValue('builder-openai');
  clean(page);
});

test('phone: Home opens plans, creates a goal for the selected bot and switches chats in place', async ({ browser, hub }) => {
  const { page: plan } = await post<{ page: { file_id: string } }>(hub, 'pages', {
    name: 'delivery-plan.html',
    title: 'Delivery plan',
    text: '<!doctype html><html><body><h1>Launch checklist</h1></body></html>',
  });
  await post(hub, 'pages/' + plan.file_id + '/links', { target: 'bot:builder-openai', role: 'plan' });
  const page = await open(browser, hub, '/fleet', PHONE);
  const home = page.getByRole('main', { name: 'Home' });
  const find = home.getByRole('searchbox');
  await find.fill('builder-openai');
  await home.getByRole('link', { name: 'Plan for builder-openai' }).tap();
  await expect(page.locator('iframe[title="Delivery plan"]')).toBeVisible();
  await page.getByTestId('layer:1').getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(find).toHaveValue('builder-openai');
  await home.getByRole('button', { name: 'Add goal for builder-openai' }).tap();
  const goal = page.getByRole('dialog', { name: 'Add goal' });
  await expect(goal.getByRole('combobox', { name: 'Owner' })).toHaveText('builder-openai');
  await goal.getByRole('textbox').fill('Improve launch reliability');
  const [creating] = await Promise.all([
    page.waitForRequest((req) => req.method() === 'POST' && new URL(req.url()).pathname === '/api/v2/goals'),
    goal.getByRole('button', { name: 'Add goal' }).tap(),
  ]);
  expect(creating.postDataJSON().owner).toBe('bot:builder-openai');
  await expect(goal).toBeHidden();
  await expect(home.getByRole('button', { name: /Improve launch reliability/ })).toBeVisible();
  await home.getByRole('button', { name: 'Message builder-openai' }).tap();
  const chat = page.getByTestId('layer:1');
  await chat.getByRole('textbox', { name: 'Message builder-openai' }).fill('What is left to launch?');
  // iOS pans and shrinks the visual viewport when the keyboard opens, leaving the layout viewport alone.
  const keyboard = (up: boolean) => page.evaluate((shown) => {
    const view = window.visualViewport!;
    Object.defineProperties(view, {
      height: { value: shown ? 420 : innerHeight, configurable: true },
      offsetTop: { value: shown ? 26 : 0, configurable: true },
    });
    view.dispatchEvent(new Event('resize'));
  }, up);
  const send = chat.getByRole('button', { name: 'Send', exact: true });
  await keyboard(true);
  await expect.poll(() => send.evaluate((el) => el.getBoundingClientRect().bottom)).toBeLessThanOrEqual(446);
  await keyboard(false);
  await send.tap();
  await expect(kind(chat, 'message').filter({ hasText: 'What is left to launch?' }).first()).toBeVisible();
  await chat.getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(find).toHaveValue('builder-openai');
  await find.clear();
  await home.getByRole('button', { name: /^Message / }).first().tap();
  const draft = chat.getByRole('textbox', { name: /^Message / });
  await draft.fill('Keep this in the first thread');
  await chat.locator('input[type="file"]').setInputFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('First thread') });
  const attachment = chat.getByRole('button', { name: 'Remove notes.txt' });
  await expect(attachment).toBeVisible();
  await chat.getByRole('button', { name: /^Next chat with / }).tap();
  await expect(draft).toHaveValue('');
  await expect(attachment).toHaveCount(0);
  await chat.getByRole('button', { name: /^Previous chat with / }).tap();
  await expect(draft).toHaveValue('Keep this in the first thread');
  await expect(attachment).toBeVisible();
  await attachment.tap();
  await chat.getByRole('button', { name: 'Close', exact: true }).tap();
  // A report dot can open a teammate one level below the visible cards.
  await home.getByRole('button', { name: 'Chat with builder-openai', exact: true }).tap();
  await expect(chat.getByRole('button', { name: /^Previous chat with / })).toBeEnabled();
  await chat.getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(home.getByTestId('home-focus')).toBeVisible();
  await expect(page).toHaveURL(hub.url + '/fleet');
  clean(page);
});

test('Home uses the theme from account settings and adds a goal', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/settings/account');
  await page.getByRole('button', { name: /^Themes, / }).click();
  await page.keyboard.press('Control+j');
  await expect(page.getByRole('dialog', { name: 'Choose a theme' })).toBeVisible();
  await page.getByRole('button', { name: 'Cloud Harbor' }).click();
  await expect(page.locator('html')).toHaveAttribute('data-skin', 'sky');
  await page.goto(hub.url + '/fleet');
  const main = page.getByRole('main', { name: 'Home' });
  await expect(main.getByRole('button', { name: 'Themes' })).toHaveCount(0);
  await expect(main.getByRole('button', { name: 'Graph', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await main.getByRole('button', { name: 'Goals', exact: true }).click();
  await expect(main.getByRole('button', { name: 'Graph', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await main.getByRole('button', { name: 'Add goal' }).click();
  const form = page.getByRole('dialog', { name: 'Add goal' });
  await form.getByRole('textbox').fill('Lower operating costs');
  await form.getByRole('button', { name: 'Add goal' }).click();
  await expect(form).toBeHidden();
  await expect(main.getByText('Lower operating costs', { exact: true }).first()).toBeVisible();
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-skin', 'sky');
  await main.getByRole('button', { name: 'Goals', exact: true }).click();
  await expect(main.getByText('Lower operating costs', { exact: true }).first()).toBeVisible();
  clean(page);
});

test('settings: create a Pool and add a standalone computer on desktop, then check it on a phone', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/settings/computers', DESKTOP);
  await page.getByRole('button', { name: 'New pool' }).click();
  const dialog = page.getByRole('dialog', { name: 'New pool' });
  await dialog.getByRole('textbox').fill('Production');
  await dialog.getByRole('button', { name: 'Create pool' }).click();
  const card = page.getByRole('region', { name: 'Production' });
  await card.getByRole('combobox', { name: 'Add machine' }).click();
  await page.getByRole('option').first().click();
  const machine = kind(card, 'computer');
  await expect(machine).toHaveCount(1);
  const key = await machine.getAttribute('data-target');
  await expect(target(page, key!)).toHaveCount(1);
  // This server has no linked cloud company. A populated pool only has local machines.
  const phone = await open(browser, hub, '/settings/computers', PHONE);
  for (const view of [page, phone]) {
    const pool = view.getByRole('region', { name: 'Production' });
    await expect(target(pool, key!)).toBeVisible();
    await expect(pool.getByRole('button', { name: /Settings/ })).toBeVisible();
    expect(await pool.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    clean(view);
  }
  await machine.click();
  await page.getByRole('combobox', { name: 'Pool', exact: true }).click();
  await page.getByRole('option', { name: 'None (standalone)' }).click();
  await expect(machine).toHaveCount(0);
  await card.getByRole('button', { name: /Settings/ }).click();
  await card.getByRole('button', { name: 'Delete pool' }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Delete pool' }).click();
  await expect(card).toHaveCount(0);
  clean(page);
});

test('phone: one Assistant call control and reachable mute and hang-up while the microphone prompt is open', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/', {
    ...PHONE,
    prep: async (context) => {
      // Both providers are available. Leave permission pending so the test never records or calls a service.
      await context.addInitScript(() => {
        if (navigator.mediaDevices) navigator.mediaDevices.getUserMedia = () => new Promise<MediaStream>(() => {});
      });
      await context.route('**/api/v2/assistant/info', async (route) => {
        const response = await route.fetch();
        if (response.status() !== 200) return route.fulfill({ response });
        await route.fulfill({ response, json: { ...(await response.json()), live_voice: true } });
      });
      await context.route('**/api/v2/config', async (route) => {
        const response = await route.fetch();
        if (response.status() !== 200) return route.fulfill({ response });
        const data = await response.json();
        await route.fulfill({ response, json: { ...data, features: { ...data.features, tico_meet: true } } });
      });
    },
  });
  await page.getByRole('button', { name: 'Message Tico', exact: true }).tap();
  const call = page.getByRole('button', { name: /^(Call|Live)$/ });
  await expect(call).toHaveCount(1);
  await call.tap();
  const bar = page.getByRole('region', { name: 'Live mode' });
  await bar.getByRole('button', { name: 'Mute', exact: true }).tap({ timeout: 5000 });
  await bar.getByRole('button', { name: 'Unmute' }).tap();
  await bar.getByRole('button', { name: 'End' }).tap();
  await expect(bar).toHaveCount(0);
  await expect(call).toHaveCount(1);
  clean(page);
});

test('phone: the bar comes back from typing with its words', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/fleet', PHONE);
  const box = page.getByRole('button', { name: 'Message Tico', exact: true });
  const find = page.getByRole('main', { name: 'Home' }).getByRole('searchbox');
  await expect(find).toBeVisible();
  const clear = 'rgba(0, 0, 0, 0)';
  await expect.poll(() => box.evaluate((el) => getComputedStyle(el).color)).not.toBe(clear);
  await find.focus();
  await expect(page.locator('.tab-box')).toBeHidden();
  // read as it is first drawn again
  const back = await page.locator('.tab-box').evaluate((el) => {
    (document.activeElement as HTMLElement).blur();
    return new Promise<string>((done) => {
      const look = () => (el.getClientRects().length ? done(getComputedStyle(el).color) : requestAnimationFrame(look));
      look();
    });
  });
  expect(back).not.toBe(clear);
  clean(page);
});

test('phone: a picked picture opens large from the composer tray and stays picked; only its 44px X removes it', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/', PHONE);
  // a phone's bar opens Tico's chat; its composer takes the files
  await page.getByRole('button', { name: 'Message Tico', exact: true }).tap();
  await expect(page.getByRole('textbox', { name: /^Message/ }).first()).toBeVisible();
  // a 1×1 PNG, drawn for real by the viewer
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==', 'base64');
  await page.locator('input[type="file"]').first().setInputFiles([
    { name: 'front.png', mimeType: 'image/png', buffer: png },
    { name: 'brief.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4') },
    { name: 'back.png', mimeType: 'image/png', buffer: png },
  ]);
  const tray = page.locator('.composer-tray');
  const removes = tray.getByRole('button', { name: /^Remove / });
  await expect(removes).toHaveCount(3);

  // the X: at least 44 × 44 px to tap, and at least 38 × 38 px of the picture still opens it
  const x = await tray.getByRole('button', { name: 'Remove front.png' }).boundingBox();
  expect(x!.width).toBeGreaterThanOrEqual(44);
  expect(x!.height).toBeGreaterThanOrEqual(44);
  const pic = (await tray.getByRole('button', { name: 'Open front.png' }).boundingBox())!;
  const opens = await page.evaluate(
    ({ left, bottom }) => {
      // the square's middle and the three corners nearest the X (its own corner is cut by the picture's rounding)
      const corners = [[left + 19, bottom - 19], [left + 37, bottom - 1], [left + 1, bottom - 37], [left + 37, bottom - 37]];
      return corners.map(([cx, cy]) => document.elementFromPoint(cx!, cy!)?.closest('button')?.getAttribute('aria-label'));
    },
    { left: pic.x, bottom: pic.y + pic.height },
  );
  expect(opens).toEqual(Array(4).fill('Open front.png'));
  await page.screenshot({ path: test.info().outputPath('tray-390.png') });

  await tray.getByRole('button', { name: 'Open front.png' }).tap();
  const viewer = page.getByRole('dialog', { name: 'front.png' });
  await expect(viewer.locator('.pv-img')).toBeVisible();
  await expect(viewer.getByText('1 of 2')).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('tray-viewer-390.png') });
  await viewer.getByRole('button', { name: 'Close', exact: true }).tap();
  await expect(page.locator('.pv-img')).toHaveCount(0);
  await expect(removes).toHaveCount(3);

  await tray.getByRole('button', { name: 'Remove front.png' }).tap();
  await expect(removes).toHaveCount(2);
  await expect(page.locator('.pv-img')).toHaveCount(0);
  clean(page);
});

test('short phone: a full tray of 25 pictures scrolls inside, Send stays on screen, and each X takes taps to its edges', async ({ browser, hub }) => {
  const page = await open(browser, hub, '/', { ...PHONE, viewport: { width: 390, height: 667 } });
  await page.getByRole('button', { name: 'Message Tico', exact: true }).tap();
  const box = page.getByRole('textbox', { name: /^Message/ }).first();
  await expect(box).toBeVisible();
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==', 'base64');
  await page.locator('input[type="file"]').first().setInputFiles(
    Array.from({ length: 25 }, (_, i) => ({ name: `p${i + 1}.png`, mimeType: 'image/png', buffer: png })),
  );
  const tray = page.locator('.composer-tray');
  await expect(tray.getByRole('button', { name: /^Remove / })).toHaveCount(25);

  // the box and Send are on the screen, and the tray scrolls inside at most about a third of it, so the chat above
  // keeps its room (without a limit its seven rows squeeze the messages and header out of sight)
  await box.fill('see these');
  await expect(box).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeInViewport({ ratio: 1 });
  const fit = await tray.evaluate((t) => ({ height: t.getBoundingClientRect().height, scrolls: t.scrollHeight > t.clientHeight }));
  expect.soft(fit.height).toBeLessThanOrEqual(667 / 3 + 1);
  expect.soft(fit.scrolls).toBe(true);

  // p1 and p2 sit side by side: every edge of p1's 44px X takes the tap, and p2 still opens over its own 38px square
  const x = (await tray.getByRole('button', { name: 'Remove p1.png' }).boundingBox())!;
  const p2 = (await tray.getByRole('button', { name: 'Open p2.png' }).boundingBox())!;
  expect(Math.abs(p2.y - (x.y + 26))).toBeLessThan(2); // the same row
  const hits = await page.evaluate(
    ({ x, p2 }) => {
      const at = (cx: number, cy: number) => document.elementFromPoint(cx, cy)?.closest('button')?.getAttribute('aria-label');
      const { x: l, y: t, width: w, height: h } = x;
      const edges = [[l + 1, t + 1], [l + w - 1, t + 1], [l + 1, t + h - 1], [l + w - 1, t + h - 1], [l + w - 1, t + h / 2], [l + w / 2, t + 1]];
      const square = [[p2.x + 19, p2.y + p2.height - 19], [p2.x + 1, p2.y + p2.height - 37], [p2.x + 37, p2.y + p2.height - 37]];
      return { edges: edges.map(([cx, cy]) => at(cx!, cy!)), square: square.map(([cx, cy]) => at(cx!, cy!)) };
    },
    { x, p2 },
  );
  expect.soft(hits.edges).toEqual(Array(6).fill('Remove p1.png'));
  expect.soft(hits.square).toEqual(Array(3).fill('Open p2.png'));
  await page.screenshot({ path: test.info().outputPath('tray-full-390x667.png') });
  clean(page);
});

test('mail setup: Agent Ops prepares one for Dana and Tico posts her its card, an old link opens on it on desktop and phone, she confirms it there, sees it on the bot and the inbox, revokes it there, and declines one that grants no access on its line on the inbox', async ({ browser, hub }) => {
  const setupOf = async (id: string) => (await sql<{ state: string }>(hub, `SELECT state FROM mail_setups WHERE id='${id}'`))[0]?.state;
  const access = async () =>
    (await sql<{ level: string }>(hub, `SELECT a.level FROM mailbox_accesses a JOIN mailboxes m ON m.id=a.mailbox_id WHERE m.address='dana@acme.example' AND a.grantee_type='bot' AND a.grantee_id='builder-claude'`))[0]?.level ?? 'none';
  const r = await fetch(`${hub.url}/_e2e/mail-setup?later=70`, { method: 'POST', headers: { Authorization: `Bearer ${hub.tokens.dana}` } });
  expect(r.ok, await r.clone().text()).toBe(true);
  const { setup } = (await r.json()) as { setup: string };
  // Preparing changed nothing: Builder Claude has no access to Dana's inbox yet.
  expect(await access()).toBe('none');

  // Tico itself posted the one card, to Dana, in words that name nothing of the setup.
  const cards = await sql<{ id: string; conversation_id: string; sender_id: string; recipient_id: string; body: string }>(
    hub,
    `SELECT id, conversation_id, sender_id, recipient_id, body FROM messages m WHERE EXISTS (SELECT 1 FROM json_each(m.refs,'$.shows') WHERE value='mail_setup:${setup}')`,
  );
  expect(cards.map((m) => m.sender_id)).toEqual(['keeper']);
  expect(cards[0]!.body).not.toMatch(/dana|builder|acme/i);

  // The card is older than the chat's newest page (50), so only the link brings it on screen: nothing here scrolls
  // before that is checked, on a phone and on a desktop.
  const after = await sql<{ n: number }>(hub, `SELECT count(*) AS n FROM messages WHERE conversation_id='${cards[0]!.conversation_id}' AND seq>(SELECT seq FROM messages WHERE id='${cards[0]!.id}')`);
  expect(after[0]!.n).toBe(70);
  const old = `/#/thread/${cards[0]!.conversation_id}?m=${cards[0]!.id}`;
  const landed = async (on: Page) => {
    await on.goto(hub.url + old);
    await expect(on).toHaveURL(new RegExp(`/threads/${cards[0]!.conversation_id}\\?m=${cards[0]!.id}`));
    await expect(target(on, `mail-setup:${setup}`)).toBeInViewport({ ratio: 0.3 });
    await expect(on.getByText('Later note 70', { exact: true })).not.toBeInViewport();
  };
  const phone = await open(browser, hub, '/tasks', PHONE);
  await landed(phone);
  await phone.screenshot({ path: test.info().outputPath('mail-setup-old-link-390.png') });
  // On a phone the waiting line's buttons go under its words: beside them they squeezed the words to a letter or two a row.
  await phone.goto(`${hub.url}/settings/agents?open=builder-claude`);
  const onPhone = target(phone, `mail-setup:${setup}`);
  await expect(onPhone.getByRole('button', { name: 'Confirm' })).toBeVisible();
  await expect(onPhone.getByRole('button', { name: 'Decline' })).toBeVisible();
  expect((await onPhone.boundingBox())!.height).toBeLessThan(600);
  await phone.screenshot({ path: test.info().outputPath('mail-setup-bot-390.png') });
  clean(phone);
  const page = await open(browser, hub, '/tasks');
  await landed(page);
  await page.screenshot({ path: test.info().outputPath('mail-setup-old-link-1440.png') });

  // The card in Dana's chat with Agent Ops: each setting before → after, what it keeps, the end date.
  const card = target(page, `mail-setup:${setup}`);
  await expect(card.getByRole('button', { name: 'Confirm setup' })).toBeVisible();
  await expect(card).toContainText('Mailbox access');
  await expect(card).toContainText('None → Read and write');
  await expect(card).toContainText('Ends 31 Jan 2027');
  await card.scrollIntoViewIfNeeded();
  await page.screenshot({ path: test.info().outputPath('mail-setup-card-1440.png') });
  await card.getByRole('button', { name: 'Confirm setup' }).click();
  await expect(card).toContainText('Set up: it applies now.');
  expect(await setupOf(setup)).toBe('active');
  expect(await access()).toBe('read_write');
  await page.screenshot({ path: test.info().outputPath('mail-setup-confirmed-1440.png') });

  // On Settings > Agents > Builder Claude, with its History.
  await page.goto(`${hub.url}/settings/agents?open=builder-claude`);
  const line = target(page, `mail-setup:${setup}`);
  await expect(line).toContainText('Confirmed by Dana');
  await line.scrollIntoViewIfNeeded();
  await page.screenshot({ path: test.info().outputPath('mail-setup-bot-1440.png') });
  await line.getByRole('button', { name: 'History' }).click();
  const history = page.getByRole('dialog', { name: 'History' });
  await expect(history).toContainText('Applied');
  await page.screenshot({ path: test.info().outputPath('mail-setup-history-1440.png') });
  await page.keyboard.press('Escape');
  await expect(history).toHaveCount(0);

  // Current setup on the inbox's page. Revoke there takes away the access it granted, so Builder Claude leaves the
  // inbox's people; what Revoke did stays readable until Done.
  const inbox = async () => {
    await page.goto(`${hub.url}/library/tools`);
    await page.locator('[data-target^="tool:mailbox"]').filter({ hasText: 'dana@acme.example' }).first().click();
  };
  await inbox();
  const onInbox = target(page, `mail-setup:${setup}`);
  await expect(onInbox).toContainText("builder-claude's setup");
  await onInbox.scrollIntoViewIfNeeded();
  await page.screenshot({ path: test.info().outputPath('mail-setup-inbox-1440.png') });
  await onInbox.getByRole('button', { name: 'Revoke' }).click();
  const revoke = page.getByRole('dialog', { name: /^Revoke/ });
  await revoke.getByRole('button', { name: 'Revoke' }).click();
  await expect(revoke.getByRole('status')).toContainText('Put back: Mailbox access');
  await expect(onInbox).toHaveCount(0);
  expect(await access()).toBe('none');
  await expect(revoke.getByRole('status')).toContainText('Put back: Mailbox access');
  await page.screenshot({ path: test.info().outputPath('mail-setup-revoked-1440.png') });
  expect(await setupOf(setup)).toBe('revoked');
  await revoke.getByRole('button', { name: 'Done' }).click();
  await expect(revoke).toHaveCount(0);

  // A setup that only sets Builder Claude's daily cap grants it no access, and the inbox's page still lists it.
  const r2 = await fetch(`${hub.url}/_e2e/mail-setup?policy_only=1`, { method: 'POST', headers: { Authorization: `Bearer ${hub.tokens.dana}` } });
  expect(r2.ok, await r2.clone().text()).toBe(true);
  const { setup: capOnly } = (await r2.json()) as { setup: string };
  expect(await access()).toBe('none');
  await inbox();
  const waiting = target(page, `mail-setup:${capOnly}`);
  await expect(waiting).toContainText("builder-claude's setup");
  await expect(waiting).toContainText('Waiting for confirm');
  await expect(waiting).toContainText('20 → 10');
  await waiting.scrollIntoViewIfNeeded();
  await expect(waiting.getByRole('button', { name: 'Confirm' })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('mail-setup-inbox-policy-only-1440.png') });
  await waiting.getByRole('button', { name: 'Decline' }).click();
  await expect(page.getByRole('status', { name: 'Mail setup' })).toContainText('Declined by Dana. Nothing changed.');
  expect(await setupOf(capOnly)).toBe('declined');
  clean(page);
});

/** Each fade of a layer's window or its dim, as the browser starts it: what fades, from and to which opacity. Slowed to
    `time`, so that a busy machine still reads each one before it ends. */
const watchFades = (page: Page, time = '1s') =>
  page.evaluate((slow) => {
    const fades: string[] = [];
    Object.assign(window, { fades });
    for (const dur of ['--dur', '--dur-enter', '--dur-leave']) document.documentElement.style.setProperty(dur, slow);
    document.addEventListener('transitionrun', (e) => {
      const el = e.target as HTMLElement;
      if (e.propertyName !== 'opacity' || !el.matches('.kit-modal, .vw, .fv-pdf-full, .kit-scrim')) return;
      const fade = el.getAnimations().find((a) => (a as CSSTransition).transitionProperty === 'opacity');
      const steps = (fade?.effect as KeyframeEffect | undefined)?.getKeyframes().map((k) => Number(Number(k.opacity).toFixed(2)));
      fades.push(`${el.matches('.kit-scrim') ? 'dim' : 'window'} ${steps?.join(' to ')}`);
    });
  }, time);
/** The fades since the last look. */
const fades = (page: Page) => page.evaluate(() => (window as unknown as { fades: string[] }).fades.splice(0).sort());

for (const [size, options] of [['a computer', DESKTOP], ['a phone', PHONE]] as const) {
  test(`${size}: a dialog fades in, kept on its page or drawn only while open, and out from where it is`, async ({ browser, hub }) => {
    const page = await open(browser, hub, '/tags', options);
    const fadesIn = async (name: string) => {
      const dialog = page.getByRole('dialog', { name });
      await expect(dialog).toBeVisible();
      await expect(dialog).toHaveCSS('opacity', '1');
      expect(await fades(page), `${name} fades in`).toEqual(['dim 0 to 1', 'window 0 to 1']);
    };
    const fadesOut = async (name: string, from: string[]) => {
      await page.keyboard.press('Escape');
      await expect(page.locator('.kit-modal')).toHaveCount(0);
      expect(await fades(page), `${name} fades out`).toEqual(from);
    };
    await watchFades(page);
    // drawn only while open
    await target(page, 'tags:new').click();
    await fadesIn('New tag');
    await fadesOut('New tag', ['dim 1 to 0', 'window 1 to 0']);
    // closed while it is still coming in: held part of the way, it leaves from there
    await target(page, 'tags:new').click();
    await expect(page.locator('.kit-modal')).toBeVisible();
    const held = await page.evaluate(() =>
      ['.kit-scrim', '.kit-modal'].map((what) => {
        const el = document.querySelector(what)!;
        for (const a of el.getAnimations()) {
          a.pause();
          a.currentTime = 200;
        }
        return Number(Number(getComputedStyle(el).opacity).toFixed(2));
      }),
    );
    for (const at of held) {
      expect(at).toBeGreaterThan(0);
      expect(at).toBeLessThan(1);
    }
    await fades(page);
    await fadesOut('New tag, half in', [`dim ${held[0]} to 0`, `window ${held[1]} to 0`]);
    // always on its page
    await page.evaluate(() => {
      history.pushState(null, '', '/settings/computers');
      dispatchEvent(new PopStateEvent('popstate'));
    });
    await page.getByRole('button', { name: 'New pool' }).click();
    await fadesIn('New pool');
    await fadesOut('New pool', ['dim 1 to 0', 'window 1 to 0']);
    // and in a browser without @starting-style (iOS 17.4)
    const dropped = await page.evaluate(() => {
      let n = 0;
      const drop = (rules: CSSRuleList, remove: (i: number) => void) => {
        for (let i = rules.length - 1; i >= 0; i--) {
          const rule = rules[i]!;
          if (rule.constructor.name === 'CSSStartingStyleRule') {
            remove(i);
            n++;
          } else if (rule instanceof CSSGroupingRule) drop(rule.cssRules, (j) => rule.deleteRule(j));
        }
      };
      for (const sheet of document.styleSheets) drop(sheet.cssRules, (i) => sheet.deleteRule(i));
      return n;
    });
    expect(dropped).toBeGreaterThan(0);
    await page.getByRole('button', { name: 'New pool' }).click();
    await fadesIn('New pool');
    await fadesOut('New pool', ['dim 1 to 0', 'window 1 to 0']);
    clean(page);
  });

  test(`${size}: a task's file and the PDF being signed over it, both drawn already open, fade in`, async ({ browser, hub }) => {
    const [draft] = hub.facts.board.tasks;
    const pdf = await PDFDocument.create();
    pdf.addPage([612, 792]);
    const form = new FormData();
    form.append('file', new Blob([Buffer.from(await pdf.save())], { type: 'application/pdf' }), 'lease.pdf');
    const added = await post<{ file_id: string }>(hub, `tasks/${draft!.id}/files`, form);
    const page = await open(browser, hub, `/tasks/launch/${draft!.number}/details`, options);
    await expect(layers(page)).toHaveCount(1);
    await expect(layers(page)).toHaveCSS('opacity', '1');
    await watchFades(page, '4s'); // reading the PDF holds the page up
    await page.evaluate((file) => {
      const to = new URL(location.href);
      to.searchParams.set('task.file', file);
      history.pushState(null, '', to);
      dispatchEvent(new PopStateEvent('popstate'));
    }, added.file_id);
    await expect(layers(page)).toHaveCount(2);
    const sign = page.getByRole('button', { name: 'Sign', exact: true });
    await expect(sign).toBeVisible();
    await expect(layers(page).last()).toHaveCSS('opacity', '1');
    // the dim of the layer under gives way meanwhile (parts.css)
    expect(await fades(page)).toEqual(['dim 0 to 1', 'dim 1 to 0', 'window 0 to 1']);
    await sign.click();
    const signing = page.getByRole('dialog', { name: /^Sign / });
    await expect(signing).toBeVisible();
    await expect(signing).toHaveCSS('opacity', '1');
    expect(await fades(page)).toEqual(['dim 0 to 1', 'dim 1 to 0', 'window 0 to 1']);
    clean(page);
  });
}
