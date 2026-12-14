// check-bundle-budget.mjs on made-up builds: each regression it exists for fails it, and a clean build passes.
// Run: `npm run test:bundle` (node's own test runner; vitest's include is src/ only).
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { checkBudget, DEFAULT_BUDGET, htmlRefs } from './check-bundle-budget.mjs';

const SCRIPT = fileURLToPath(new URL('./check-bundle-budget.mjs', import.meta.url));
const BUDGET = {
  base: '/next/',
  entry: 'index.html',
  js: { raw: 10_000, gzip: 4_000 },
  css: { raw: 4_000, gzip: 2_000 },
  stylesheets: 3,
  jsFiles: 4,
  forbidden: [
    { what: 'marked (Markdown parser)', chunk: '^marked[.-]', module: 'node_modules/marked/', text: 'marked(): input parameter is undefined or null' },
    { what: 'livekit-client (calls)', chunk: '^livekit-client[.-]', module: 'node_modules/livekit-client/', text: 'livekit.VideoLayer' },
    { what: 'pdfjs-dist (PDF reader)', chunk: '^pdf(\\.worker)?(\\.min)?-', module: 'node_modules/pdfjs-dist/', text: 'pdfjs_internal_id_' },
  ],
};

const dirs = [];
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

/** Text that gzip cannot shrink much, so a raw ceiling and a gzip ceiling both bite. */
const noise = (n, seed = 1) => {
  let x = seed;
  let s = '';
  while (s.length < n) {
    x = (x * 1103515245 + 12345) % 2 ** 31;
    s += x.toString(36);
  }
  return s.slice(0, n);
};

/** A build as Vite writes one: index.html, the manifest, and assets. `over` changes or adds manifest entries and
    files. The clean one: an entry importing a shared chunk (which index.html does not preload),
    one stylesheet each, and a lazy chunk carrying every forbidden library, which the first load must not count. */
function build({ html, manifest = {}, files = {} } = {}) {
  const dir = mkdtempSync(path.join(tmpdir(), 'bundle-budget-'));
  dirs.push(dir);
  const all = {
    'assets/index-AAAA1111.js': `import"./router-BBBB2222.js";${noise(2_000)}`,
    'assets/router-BBBB2222.js': noise(1_500, 2),
    'assets/index-CCCC3333.css': `body{color:red}${noise(500, 3)}`,
    'assets/router-DDDD4444.css': 'a{color:blue}',
    'assets/Viewer-EEEE5555.js': 'marked(): input parameter is undefined or null;livekit.VideoLayer;pdfjs_internal_id_',
    'assets/livekit-client.esm-FFFF6666.js': 'livekit.VideoLayer',
    'boot.js': 'document.documentElement.dataset.theme="dark"',
    ...files,
  };
  const entries = {
    'index.html': {
      file: 'assets/index-AAAA1111.js',
      name: 'index',
      src: 'index.html',
      isEntry: true,
      imports: ['_router-BBBB2222.js'],
      dynamicImports: ['src/features/files/Viewer.tsx', 'node_modules/livekit-client/dist/livekit-client.esm.mjs'],
      css: ['assets/index-CCCC3333.css'],
    },
    '_router-BBBB2222.js': { file: 'assets/router-BBBB2222.js', name: 'router', css: ['assets/router-DDDD4444.css'] },
    'src/features/files/Viewer.tsx': { file: 'assets/Viewer-EEEE5555.js', src: 'src/features/files/Viewer.tsx', isDynamicEntry: true },
    'node_modules/livekit-client/dist/livekit-client.esm.mjs': {
      file: 'assets/livekit-client.esm-FFFF6666.js',
      src: 'node_modules/livekit-client/dist/livekit-client.esm.mjs',
      isDynamicEntry: true,
    },
    ...manifest,
  };
  const page =
    html ??
    `<!doctype html><html><head><script src="/next/boot.js"></script>
<script type="module" crossorigin src="/next/assets/index-AAAA1111.js"></script>
<link rel="stylesheet" crossorigin href="/next/assets/index-CCCC3333.css">
<link rel="stylesheet" crossorigin href="/next/assets/router-DDDD4444.css">
<link rel="preconnect" href="https://fonts.example">
</head><body><div id="root"></div></body></html>`;
  for (const [f, text] of Object.entries(all)) {
    mkdirSync(path.dirname(path.join(dir, f)), { recursive: true });
    writeFileSync(path.join(dir, f), text);
  }
  writeFileSync(path.join(dir, 'index.html'), page);
  mkdirSync(path.join(dir, '.vite'));
  writeFileSync(path.join(dir, '.vite', 'manifest.json'), JSON.stringify(entries));
  return dir;
}

const kinds = (r) => r.failures.map((f) => f.kind);

test('a clean build passes: the entry, its static imports and their CSS counted, the lazy chunks not', () => {
  const r = checkBudget(build(), BUDGET);
  assert.deepEqual(r.failures, []);
  assert.deepEqual(r.rows.filter((x) => x.kind === 'js').map((x) => x.file).sort(), ['assets/index-AAAA1111.js', 'assets/router-BBBB2222.js', 'boot.js']);
  assert.deepEqual(r.rows.filter((x) => x.kind === 'css').map((x) => x.file).sort(), ['assets/index-CCCC3333.css', 'assets/router-DDDD4444.css']);
  assert.equal(r.totals.stylesheetLinks, 2);
  assert.ok(r.totals.js.gzip > 0 && r.totals.js.gzip < r.totals.js.raw);
});

test('a static import reached only through the manifest is counted (index.html need not preload it)', () => {
  const dir = build({
    manifest: {
      '_router-BBBB2222.js': { file: 'assets/router-BBBB2222.js', imports: ['_deep-GGGG7777.js'] },
      '_deep-GGGG7777.js': { file: 'assets/deep-GGGG7777.js' },
    },
    files: { 'assets/deep-GGGG7777.js': noise(9_000, 4) },
  });
  const r = checkBudget(dir, BUDGET);
  assert.ok(r.rows.some((x) => x.file === 'assets/deep-GGGG7777.js'));
  assert.deepEqual(kinds(r).sort(), ['js-gzip', 'js-raw']);
});

test('oversized first-load JS fails on raw bytes, and on gzip bytes alone', () => {
  const big = build({ files: { 'assets/router-BBBB2222.js': noise(9_000, 5) } });
  assert.deepEqual(kinds(checkBudget(big, BUDGET)).sort(), ['js-gzip', 'js-raw']);
  // repetitive code gzips well: under the raw ceiling with room to spare, it still fails a tight gzip one
  const r = checkBudget(build(), { ...BUDGET, js: { raw: 10_000, gzip: 1_000 } });
  assert.deepEqual(kinds(r), ['js-gzip']);
});

test('oversized first-load CSS fails, a stylesheet the entry imports counted as one index.html links', () => {
  const linked = build({ files: { 'assets/index-CCCC3333.css': noise(5_000, 6) } });
  assert.deepEqual(kinds(checkBudget(linked, BUDGET)).sort(), ['css-gzip', 'css-raw']);
  // the shared chunk's stylesheet, known from the manifest alone
  const imported = build({
    html: '<script type="module" src="/next/assets/index-AAAA1111.js"></script><link rel="stylesheet" href="/next/assets/index-CCCC3333.css">',
    files: { 'assets/router-DDDD4444.css': noise(5_000, 6) },
  });
  assert.deepEqual(kinds(checkBudget(imported, BUDGET)).sort(), ['css-gzip', 'css-raw']);
});

test('a first load split into more JS files than its ceiling fails, however small they are', () => {
  const dir = build({
    manifest: {
      '_router-BBBB2222.js': { file: 'assets/router-BBBB2222.js', imports: ['_a-JJJJ0001.js', '_b-JJJJ0002.js'] },
      '_a-JJJJ0001.js': { file: 'assets/a-JJJJ0001.js' },
      '_b-JJJJ0002.js': { file: 'assets/b-JJJJ0002.js' },
    },
    files: { 'assets/a-JJJJ0001.js': 'export{}', 'assets/b-JJJJ0002.js': 'export{}' },
  });
  const r = checkBudget(dir, BUDGET);
  assert.equal(r.totals.js.files, 5);
  assert.deepEqual(kinds(r), ['js-files']);
});

test('too many stylesheet links in index.html fail', () => {
  const links = Array.from({ length: 5 }, (_, i) => `<link rel="stylesheet" href="/next/assets/s${i}-HHHH000${i}.css">`).join('\n');
  const files = Object.fromEntries(Array.from({ length: 5 }, (_, i) => [`assets/s${i}-HHHH000${i}.css`, 'p{}']));
  const dir = build({ html: `<script type="module" src="/next/assets/index-AAAA1111.js"></script>\n${links}`, files });
  const r = checkBudget(dir, BUDGET);
  assert.equal(r.totals.stylesheetLinks, 5);
  assert.deepEqual(kinds(r), ['stylesheets']);
});

test('a forbidden library made eager fails: by its chunk name, by its module path, by its code folded into a shared chunk', () => {
  // livekit-client imported statically: its own chunk joins the entry's imports
  const byChunk = build({
    manifest: {
      'index.html': {
        file: 'assets/index-AAAA1111.js',
        src: 'index.html',
        isEntry: true,
        imports: ['_router-BBBB2222.js', 'node_modules/livekit-client/dist/livekit-client.esm.mjs'],
        css: ['assets/index-CCCC3333.css'],
      },
    },
  });
  const chunk = checkBudget(byChunk, BUDGET).failures.filter((f) => f.kind === 'forbidden').map((f) => f.message);
  assert.ok(chunk.some((m) => m.includes('livekit-client') && m.includes('livekit-client.esm-FFFF6666.js is on the first load')), chunk.join('\n'));
  assert.ok(chunk.some((m) => m.includes('imported statically from the entry')), chunk.join('\n'));

  // marked folded into the router's shared chunk: no chunk of its own, only its code
  const folded = build({ files: { 'assets/router-BBBB2222.js': `${noise(500, 7)};throw new Error("marked(): input parameter is undefined or null")` } });
  const text = checkBudget(folded, BUDGET).failures;
  assert.deepEqual(text.map((f) => f.kind), ['forbidden']);
  assert.match(text[0].message, /^marked \(Markdown parser\): assets\/router-BBBB2222\.js carries its code/);

  // pdf.js's worker preloaded from index.html
  const preloaded = build({
    html: '<script type="module" src="/next/assets/index-AAAA1111.js"></script><link rel="modulepreload" href="/next/assets/pdf.worker.min-IIII8888.mjs">',
    files: { 'assets/pdf.worker.min-IIII8888.mjs': 'worker' },
  });
  assert.ok(checkBudget(preloaded, BUDGET).failures.some((f) => f.kind === 'forbidden' && f.message.startsWith('pdfjs-dist')));
});

test("the real budget: each library's own code folded into a shared first-load chunk is caught", () => {
  const real = JSON.parse(readFileSync(DEFAULT_BUDGET, 'utf8'));
  const signed = real.forbidden.filter((rule) => rule.text);
  assert.ok(signed.some((rule) => rule.what.startsWith('Mermaid')) && signed.some((rule) => rule.what.startsWith('Shiki')));
  for (const rule of signed) {
    const dir = build({ files: { 'assets/router-BBBB2222.js': `${noise(300, 8)};throw new Error(${JSON.stringify(rule.text)})` } });
    const failed = checkBudget(dir, { ...real, js: {}, css: {}, stylesheets: null }).failures;
    assert.deepEqual(
      failed.map((f) => f.message),
      [`${rule.what}: assets/router-BBBB2222.js carries its code ("${rule.text}")`],
    );
  }
});

test('a first-load file missing from the build fails rather than counting as nothing', () => {
  const dir = build({ html: '<script type="module" src="/next/assets/index-AAAA1111.js"></script><link rel="stylesheet" href="/next/assets/gone-JJJJ9999.css">' });
  assert.deepEqual(kinds(checkBudget(dir, BUDGET)), ['missing']);
});

test('index.html references: scripts, module preloads and stylesheets, nothing else', () => {
  const refs = htmlRefs(
    `<script>inline()</script><script src='/a.js'></script><link rel="modulepreload" crossorigin href="/b.js">
<link href="/c.css" rel="stylesheet"><link rel="icon" href="/i.png"><link rel="preload" as="font" href="/f.woff2">`,
  );
  assert.deepEqual(refs, { scripts: ['/a.js'], preloads: ['/b.js'], stylesheets: ['/c.css'] });
});

test('the command prints the table, exits 1 with a fix over budget, 0 within it, 2 with no build', () => {
  const budget = path.join(build(), 'budget.json');
  const run = (dir, b = BUDGET) => {
    writeFileSync(budget, JSON.stringify(b));
    return spawnSync(process.execPath, [SCRIPT, '--dir', dir, '--budget', budget], { encoding: 'utf8' });
  };
  const ok = run(build());
  assert.equal(ok.status, 0, ok.stderr);
  assert.match(ok.stdout, /assets\/index-AAAA1111\.js/);
  assert.match(ok.stdout, /first-load JS: {2}3 files \/ 4, \d+ B raw \/ 10\.0 kB/);
  assert.match(ok.stdout, /within every ceiling/);

  const over = run(build(), { ...BUDGET, js: { raw: 100 } });
  assert.equal(over.status, 1);
  assert.match(over.stdout, /first-load JS is .* raw, over its 100 B ceiling/);
  assert.match(over.stdout, /How to fix: .*import\(\)/);

  const none = run(path.join(tmpdir(), 'bundle-budget-no-such-build'));
  assert.equal(none.status, 2);
  assert.match(none.stderr, /run `npm run build` in web\/ first/);
});
