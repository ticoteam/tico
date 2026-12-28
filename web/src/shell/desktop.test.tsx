import { afterEach, describe, expect, it } from 'vitest';

/* The Mac desktop app's window frame (desktop.css): what a press moves the window from, and what stays the page's own.
   Electron reads `-webkit-app-region` as inherited: a part with none of its own takes its nearest ancestor's, and a
   press on a drag part moves the window and never selects its text. jsdom computes neither, so the test resolves it
   the same way from the stylesheet's own rules. */

// Read with node's fs, as pageKit.test.ts does: web's types leave node out, and `?raw` CSS is empty under vitest.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
const CSS = fs.readFileSync(new URL('./desktop.css', here), 'utf8');

/** Each top-level rule that sets the app region, in the file's order. */
const RULES = CSS.replace(/\/\*[\s\S]*?\*\//g, '')
  .split('}')
  .map((r) => r.split('{'))
  .filter((r): r is [string, string] => r.length === 2)
  .flatMap(([sel, body]) => {
    const m = /-webkit-app-region:\s*(drag|no-drag)/.exec(body);
    return m ? [{ selectors: sel.split(/,(?![^(]*\))/).map((s) => s.trim()), region: m[1]! }] : [];
  });

/** The region Electron gives a part: its own (the last rule that names it), else its nearest ancestor's. */
function region(el: Element | null): string {
  for (let e = el; e; e = e.parentElement) {
    let own: string | undefined;
    for (const r of RULES) if (r.selectors.some((s) => !s.includes('::') && e.matches(s))) own = r.region;
    if (own) return own;
  }
  return 'none';
}

// The desktop's frame as Desk.tsx draws it: the title bar, then the row of the rail, Tico and the page on the ground.
const DESK = `
  <div class="shell-col">
    <div class="app-tico shell-frame has-trail desk">
      <header class="shell-title"><span class="trail">Inbox</span></header>
      <div class="desk-row">
        <nav class="desk-rail"><span class="rail-text">Team</span><button type="button">Inbox</button></nav>
        <div class="desk-tico"><p class="tico-text">Ask Tico</p></div>
        <div class="desk-ws">
          <div class="desk-wspage">
            <main class="pane page ibx">
              <header class="ibx-top"><h1>Inbox</h1></header>
              <article class="ibx-card"><h2 class="ibx-title">Roll firmware 2.4 out</h2><p class="ibx-request">Ring 1 is 50 units</p></article>
            </main>
            <section class="pane">
              <header class="page-head"><h1>Tasks</h1></header>
              <div class="stage-head"><h2 class="sec-name">Doing</h2></div>
              <p class="page-text">A task</p>
            </section>
          </div>
        </div>
        <div class="desk-modal" role="dialog">
          <header class="page-head"><span class="col-sub">Model</span></header>
          <header class="side-head"><span class="head-sub">Chat</span></header>
        </div>
      </div>
    </div>
    <div class="vw">
      <header class="side-head"><span class="vw-sub">Task chat</span></header>
      <div class="stage-head"><span class="vw-sec">Files</span></div>
    </div>
  </div>`;

const PHONE = `
  <div class="shell-col">
    <div class="phone">
      <div class="pg"><main class="pane page ibx"><header class="ibx-top"><h1>Inbox</h1></header></main></div>
    </div>
  </div>`;

const $ = (s: string) => document.querySelector(s);

describe('the Mac desktop window frame', () => {
  afterEach(() => {
    delete document.documentElement.dataset.desktop;
    document.body.innerHTML = '';
  });

  it("leaves the Inbox card's text selectable: a press there is the page's, not the window's", () => {
    document.documentElement.dataset.desktop = 'mac';
    document.body.innerHTML = DESK;
    expect(region($('.ibx-title'))).toBe('no-drag');
    expect(region($('.ibx-request'))).toBe('no-drag');
  });

  it("keeps every part of the desk's row the page's own: the rail, Tico and any page", () => {
    document.documentElement.dataset.desktop = 'mac';
    document.body.innerHTML = DESK;
    expect(region($('.rail-text'))).toBe('no-drag');
    expect(region($('.tico-text'))).toBe('no-drag');
    expect(region($('.page-text'))).toBe('no-drag');
  });

  it('still moves the window from the ground, the title bar and a sheet head', () => {
    document.documentElement.dataset.desktop = 'mac';
    document.body.innerHTML = DESK;
    expect(region($('.desk-row'))).toBe('drag');
    expect(region($('.shell-title .trail'))).toBe('drag');
    expect(region($('.page-head h1'))).toBe('drag');
    expect(region($('.desk-rail button'))).toBe('no-drag');
  });

  it('leaves scrollable stage-head headings and floating modal headers selectable (no-drag)', () => {
    document.documentElement.dataset.desktop = 'mac';
    document.body.innerHTML = DESK;
    expect(region($('.desk-wspage .stage-head .sec-name'))).toBe('no-drag');
    expect(region($('.desk-modal .col-sub'))).toBe('no-drag');
    expect(region($('.desk-modal .head-sub'))).toBe('no-drag');
    expect(region($('.vw .vw-sub'))).toBe('no-drag');
    expect(region($('.vw .vw-sec'))).toBe('no-drag');
  });

  it('gives narrow Mac phone layout top clearance and a top drag strip while keeping body no-drag', () => {
    document.documentElement.dataset.desktop = 'mac';
    document.body.innerHTML = PHONE;
    expect(region($('.phone .ibx-top h1'))).toBe('no-drag');
    expect(CSS).toMatch(/\.phone\{[^}]*--sat:\s*var\(--desktop-inset-top\)/);
    expect(CSS).toMatch(/\.phone::before\{[^}]*-webkit-app-region:\s*drag/);
    expect(CSS).toMatch(/\.phone:not\(\[data-split\]\)>\.pg\{[^}]*padding-top:\s*calc\(var\(--desktop-inset-top\)\)/);
  });

  it('keeps full-screen Viewer below the Mac window buttons and title bar', () => {
    expect(CSS).toMatch(/:root\[data-desktop="mac"\]:not\(\[data-layout="cards"\]\)\s+\.vw-viewport\{[^}]*padding-top:\s*calc\(max\(var\(--s-4\),\s*var\(--desktop-inset-top\)\s*\+\s*var\(--s-2\)\)\)/);
    expect(CSS).toMatch(/:root\[data-desktop="mac"\]\[data-layout="cards"\]\s+\.vw\{[^}]*padding-top:\s*calc\(max\(env\(safe-area-inset-top\),\s*var\(--desktop-inset-top\)\)\)/);
  });

  it('sets no region outside the Mac app', () => {
    document.body.innerHTML = DESK;
    expect(region($('.ibx-title'))).toBe('none');
    expect(region($('.desk-row'))).toBe('none');
  });
});
