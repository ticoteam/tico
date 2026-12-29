// The first load's weight: the files a browser fetches before the app can draw, measured on the build
// (`npm run build`, into build/web) against the ceilings in bundle-budget.json. Run: `npm run check:bundle`.
//
// The first load is index.html's own scripts, module preloads and stylesheets, plus everything its entry imports
// statically, as the Vite manifest (build/web/.vite/manifest.json) lists it, so a static import index.html does not
// preload is counted too. A dynamic import() is a later load and is not counted. `jsFiles` caps how many JS files the
// first load is: vite.config.ts gathers it into a few chunks, and each file more is another request, or another round
// trip when the browser finds it only after another arrives. A library the first load must never carry (a Markdown
// parser, a call client, a PDF reader) is named in `forbidden`: by its chunk's file name, by its module path in the
// manifest, or by a string of its own that survives minification, for when it is folded into a shared chunk.
//
// Prints a table of every first-load file (raw and gzip bytes) and the totals, passing or not, so a ceiling can be
// set from the numbers CI printed. Exits 1 over budget, 2 when the build or the budget cannot be read.
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_BUDGET = path.join(HERE, '..', 'bundle-budget.json');

export class BuildMissing extends Error {}

/** The attributes of one tag, lowercased names. */
function attributes(tag) {
  const out = {};
  for (const m of tag.matchAll(/([a-zA-Z:-]+)\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))/g)) out[m[1].toLowerCase()] = m[3] ?? m[4] ?? m[5] ?? '';
  return out;
}

/** index.html's own first-load references: classic and module scripts, module preloads, stylesheets. */
export function htmlRefs(html) {
  const scripts = [];
  const preloads = [];
  const stylesheets = [];
  for (const [tag] of html.matchAll(/<script\b[^>]*>/gi)) {
    const a = attributes(tag);
    if (a.src) scripts.push(a.src);
  }
  for (const [tag] of html.matchAll(/<link\b[^>]*>/gi)) {
    const a = attributes(tag);
    const rel = (a.rel ?? '').toLowerCase().split(/\s+/);
    if (!a.href) continue;
    if (rel.includes('modulepreload')) preloads.push(a.href);
    else if (rel.includes('stylesheet')) stylesheets.push(a.href);
  }
  return { scripts, preloads, stylesheets };
}

/** A reference from index.html as a path under the build, or null for another origin's file. */
function local(ref, base) {
  if (/^([a-z]+:)?\/\//i.test(ref) || ref.startsWith('data:')) return null;
  const bare = ref.split(/[?#]/)[0];
  if (base && bare.startsWith(base)) return bare.slice(base.length);
  return bare.replace(/^\.?\//, '');
}

/** The first load's files: `{ js, css, stylesheetLinks, chunks }`, each file a path under the build. `chunks` are the
    manifest entries the entry reaches statically (for the forbidden module paths). */
export function initialFiles(dir, budget) {
  const htmlPath = path.join(dir, budget.entry ?? 'index.html');
  const manifestPath = path.join(dir, '.vite', 'manifest.json');
  if (!existsSync(htmlPath)) throw new BuildMissing(`no ${path.relative(process.cwd(), htmlPath)}: run \`npm run build\` in web/ first`);
  if (!existsSync(manifestPath)) throw new BuildMissing(`no ${path.relative(process.cwd(), manifestPath)}: the build needs \`build.manifest: true\` (vite.config.ts)`);
  const refs = htmlRefs(readFileSync(htmlPath, 'utf8'));
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
  const entryName = budget.entry ?? 'index.html';
  const entryKey = Object.hasOwn(manifest, entryName) ? entryName : Object.keys(manifest).find((k) => manifest[k].isEntry && manifest[k].src === entryName);
  if (!entryKey) throw new BuildMissing(`the manifest has no entry for ${entryName}`);

  const js = new Set();
  const css = new Set();
  const chunks = [];
  const seen = new Set();
  const walk = (key) => {
    if (seen.has(key)) return;
    seen.add(key);
    const chunk = manifest[key];
    if (!chunk) return;
    chunks.push({ key, ...chunk });
    if (chunk.file) js.add(chunk.file);
    for (const f of chunk.css ?? []) css.add(f);
    for (const k of chunk.imports ?? []) walk(k);
  };
  walk(entryKey);

  for (const ref of [...refs.scripts, ...refs.preloads]) {
    const f = local(ref, budget.base);
    if (f) js.add(f);
  }
  const links = refs.stylesheets.map((r) => local(r, budget.base)).filter((f) => f !== null);
  for (const f of links) css.add(f);
  return { js: [...js], css: [...css], stylesheetLinks: refs.stylesheets.length, chunks };
}

const size = (dir, file) => {
  const full = path.join(dir, file);
  if (!existsSync(full)) return null;
  const bytes = readFileSync(full);
  return { file, raw: bytes.length, gzip: gzipSync(bytes).length, text: bytes.toString('utf8') };
};

/** Measure the first load against the budget: `{ rows, totals, failures }`. */
export function checkBudget(dir, budget) {
  const found = initialFiles(dir, budget);
  const failures = [];
  const measure = (files, kind) =>
    files.flatMap((f) => {
      const s = size(dir, f);
      if (!s) {
        failures.push({ kind: 'missing', message: `${f} is on the first load but not in the build` });
        return [];
      }
      return [{ ...s, kind }];
    });
  const rows = [...measure(found.js, 'js'), ...measure(found.css, 'css')];
  const sum = (kind, key) => rows.filter((r) => r.kind === kind).reduce((n, r) => n + r[key], 0);
  const totals = {
    js: { raw: sum('js', 'raw'), gzip: sum('js', 'gzip'), files: found.js.length },
    css: { raw: sum('css', 'raw'), gzip: sum('css', 'gzip'), files: found.css.length },
    stylesheetLinks: found.stylesheetLinks,
  };

  for (const kind of ['js', 'css']) {
    for (const key of ['raw', 'gzip']) {
      const cap = budget[kind]?.[key];
      if (cap != null && totals[kind][key] > cap)
        failures.push({ kind: `${kind}-${key}`, message: `first-load ${kind.toUpperCase()} is ${fmt(totals[kind][key])} ${key}, over its ${fmt(cap)} ceiling` });
    }
  }
  if (budget.jsFiles != null && totals.js.files > budget.jsFiles)
    failures.push({ kind: 'js-files', message: `the first load is ${totals.js.files} JS files, over its ceiling of ${budget.jsFiles}` });
  if (budget.stylesheets != null && totals.stylesheetLinks > budget.stylesheets)
    failures.push({ kind: 'stylesheets', message: `index.html links ${totals.stylesheetLinks} stylesheets, over its ceiling of ${budget.stylesheets}` });

  for (const rule of budget.forbidden ?? []) {
    const chunkName = rule.chunk ? new RegExp(rule.chunk) : null;
    for (const r of rows) {
      if (r.kind !== 'js') continue;
      if (chunkName?.test(path.basename(r.file))) failures.push({ kind: 'forbidden', message: `${rule.what}: its chunk ${r.file} is on the first load` });
      else if (rule.text && r.text.includes(rule.text)) failures.push({ kind: 'forbidden', message: `${rule.what}: ${r.file} carries its code ("${rule.text}")` });
    }
    if (rule.module)
      for (const c of found.chunks)
        if (c.src?.includes(rule.module) || c.key.includes(rule.module)) failures.push({ kind: 'forbidden', message: `${rule.what}: ${c.src ?? c.key} is imported statically from the entry` });
  }
  return { rows, totals, failures };
}

export const fmt = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)} kB` : `${n} B`);

/** The table and the verdict, as printed. */
export function report({ rows, totals, failures }, budget) {
  const width = Math.max(4, ...rows.map((r) => r.file.length));
  const line = (a, b, c) => `${a.padEnd(width)}  ${b.padStart(10)}  ${c.padStart(10)}`;
  const out = [line('file', 'raw', 'gzip')];
  for (const r of [...rows].sort((a, b) => b.raw - a.raw)) out.push(line(r.file, fmt(r.raw), fmt(r.gzip)));
  const cap = (kind, key) => (budget[kind]?.[key] != null ? ` / ${fmt(budget[kind][key])}` : '');
  out.push(
    '',
    `first-load JS:  ${totals.js.files} files${budget.jsFiles != null ? ` / ${budget.jsFiles}` : ''}, ${totals.js.raw} B raw${cap('js', 'raw')}, ${totals.js.gzip} B gzip${cap('js', 'gzip')}`,
    `first-load CSS: ${totals.css.files} files, ${totals.css.raw} B raw${cap('css', 'raw')}, ${totals.css.gzip} B gzip${cap('css', 'gzip')}`,
    `stylesheet links in index.html: ${totals.stylesheetLinks}${budget.stylesheets != null ? ` / ${budget.stylesheets}` : ''}`,
  );
  if (!failures.length) {
    out.push('', 'bundle budget: within every ceiling');
    return out.join('\n');
  }
  out.push('', `bundle budget: ${failures.length} problem${failures.length === 1 ? '' : 's'}`);
  for (const f of failures) out.push(`  - ${f.message}`);
  out.push(
    '',
    'How to fix: load what the first page does not need with import() at the point of use (a lazy() component, a',
    "route's lazy component, `await import('...')` in the handler), and never import a feature's exports barrel or a",
    'heavy library from the shell. Too many first-load files: a module the page loads at once that is not in the',
    "`vendor` or `app` chunk (vite.config.ts's codeSplitting groups). Growth the first load really needs: raise the",
    'ceiling in web/bundle-budget.json in',
    'the same pull request and say why there.',
  );
  return out.join('\n');
}

function main(argv) {
  let dir = null;
  let budgetPath = DEFAULT_BUDGET;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--dir') dir = argv[++i];
    else if (argv[i] === '--budget') budgetPath = argv[++i];
    else {
      console.error(`usage: check-bundle-budget.mjs [--dir <build>] [--budget <bundle-budget.json>] (unknown ${argv[i]})`);
      return 2;
    }
  }
  let budget;
  try {
    budget = JSON.parse(readFileSync(budgetPath, 'utf8'));
  } catch (e) {
    console.error(`bundle budget: cannot read ${budgetPath}: ${e.message}`);
    return 2;
  }
  const build = dir ?? path.resolve(path.dirname(budgetPath), budget.build ?? '../build/web');
  try {
    const result = checkBudget(build, budget);
    console.log(report(result, budget));
    return result.failures.length ? 1 : 0;
  } catch (e) {
    if (!(e instanceof BuildMissing)) throw e;
    console.error(`bundle budget: ${e.message}`);
    return 2;
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) process.exitCode = main(process.argv.slice(2));
