import { readdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import zlib, { brotliCompress, gzip as gzipCompress } from 'node:zlib';
import babel from '@rolldown/plugin-babel';
import { tanstackRouter } from '@tanstack/router-plugin/vite';
import react, { reactCompilerPreset } from '@vitejs/plugin-react';
import type { Plugin } from 'vite';
import { configDefaults, defineConfig } from 'vitest/config';

const server = 'http://127.0.0.1:8765';
// The server refuses writes from another origin; through the proxy the page's writes come from the server's own.
const toServer = { target: server, changeOrigin: false, headers: { origin: server } };

/* The first load in a handful of files. Left to itself Rolldown splits the page's first load by which lazy routes also
   use each module: some 160 chunks, most under 5 kB, that the browser found over four round trips (it will not merge
   them into the entry, whose lazy routes would then import it back). Every module the page loads at once (Rolldown's
   `$initial`: reached from an entry through imports it really uses, so a barrel's export only a lazy route uses stays
   with that route) goes instead into one of two chunks: `vendor` (node_modules, which changes rarely, so it stays cached
   across releases) and `app`. A lazy route's chunk imports from them.
   The diagram frame (mermaid-sandbox.html) is an entry too: whatever it can reach (its static and dynamic imports, read
   at buildEnd) is left to Rolldown, so the frame never loads the app and the app never loads Mermaid, except Vite's own
   helpers (the module preload polyfill, the preload helper), which both pages use: they are `shared`, a chunk of their
   own.
   The server serves everything the frame can reach without a sign-in (backend/web_routes.py sandbox_files follows its
   dynamic imports too), so the build fails if a change ever makes the frame, or a chunk it loads later, import `app`,
   `vendor` or the page's entry. */
const page = fileURLToPath(new URL('./index.html', import.meta.url));
const sandbox = fileURLToPath(new URL('./mermaid-sandbox.html', import.meta.url));
const sandboxGraph = new Set<string>();
const pageScripts = new Set<string>();
// The page's own scripts (src/main.tsx) stay in its entry chunk: with nothing in it Rolldown drops that chunk, and the
// manifest's index.html with it, which names the build the server serves (backend/web_routes.py build_name).
const onPage = (id: string) => id !== page && !pageScripts.has(id) && !sandboxGraph.has(id);
const codeSplitting = {
  // A captured module's own imports are not taken with it: a barrel's other exports would follow into the first load.
  includeDependenciesRecursively: false,
  groups: [
    { name: 'shared', test: /^\0vite\//, priority: 3 },
    { name: 'vendor', tags: ['$initial' as const], test: (id: string) => onPage(id) && /[\\/]node_modules[\\/]/.test(id), priority: 2 },
    { name: 'app', tags: ['$initial' as const], test: onPage, priority: 1 },
  ],
};

/* What a later page preloads: only what the first load did not already bring. index.html keeps Vite's preloads, which
   are the whole first load: a few files, all used at once, so the browser fetches them in one round trip. */
const firstLoad = new Set<string>();
const preloads: Plugin = {
  name: 'tico:preloads',
  apply: 'build',
  buildEnd() {
    pageScripts.clear();
    for (const id of this.getModuleInfo(page)?.importedIds ?? []) if (!id.startsWith('\0')) pageScripts.add(id);
    sandboxGraph.clear();
    const todo = [sandbox];
    for (let id = todo.pop(); id !== undefined; id = todo.pop()) {
      if (sandboxGraph.has(id)) continue;
      sandboxGraph.add(id);
      const info = this.getModuleInfo(id);
      todo.push(...(info?.importedIds ?? []), ...(info?.dynamicallyImportedIds ?? []));
    }
  },
  generateBundle: {
    order: 'pre',
    handler(_options, bundle) {
      const chunks = new Map(Object.values(bundle).flatMap((c) => (c.type === 'chunk' ? [[c.fileName, c] as const] : [])));
      const closure = (from: string | undefined, includeDynamic = false) => {
        const seen = new Set<string>();
        const walk = (file: string) => {
          if (seen.has(file)) return;
          seen.add(file);
          const chunk = chunks.get(file);
          for (const f of [...(chunk?.imports ?? []), ...(includeDynamic ? (chunk?.dynamicImports ?? []) : [])]) walk(f);
        };
        if (from) walk(from);
        return seen;
      };
      const entryOf = (html: string) => [...chunks.values()].find((c) => c.isEntry && c.facadeModuleId === html)?.fileName;
      firstLoad.clear();
      for (const f of closure(entryOf(page))) firstLoad.add(f);
      if (!firstLoad.size) this.error('no entry chunk for index.html: the manifest would not name the build');
      for (const f of closure(entryOf(sandbox), true))
        if (['app', 'vendor', 'index'].includes(chunks.get(f)?.name ?? ''))
          this.error(`the diagram frame (mermaid-sandbox.html) reaches the app's first-load chunk ${f}`);
    },
  },
};

/* The page's first script (public/boot.js) under a name of its content, among the assets the browser keeps for good
   (backend/web_routes.py IMMUTABLE). Under its own name every load waited for the server to say it had not changed. */
let boot = '';
const bootAsset: Plugin = {
  name: 'tico:boot',
  apply: 'build',
  generateBundle: {
    order: 'pre',
    async handler() {
      const source = await readFile(fileURLToPath(new URL('./public/boot.js', import.meta.url)));
      boot = this.getFileName(this.emitFile({ type: 'asset', name: 'boot.js', source }));
    },
  },
  transformIndexHtml: {
    order: 'post',
    handler(html, { path: file }) {
      if (file !== '/index.html') return html;
      if (!html.includes('/next/boot.js')) throw new Error('index.html no longer loads boot.js');
      return html.replace('/next/boot.js', `/next/${boot}`);
    },
  },
};

/* Each text file of the build is also written compressed beside it (x.js.br, x.js.gz), so the server sends those bytes
   with no work of its own (backend/web_routes.py). Only where it pays: 1 kB and up, and only when smaller. Source maps
   are left alone: they are not served, and the Dockerfile compares two builds without them. */
const COMPRESSIBLE = /\.(?:m?js|css|html|svg|json|wasm|webmanifest|txt)$/;
const brotli = promisify(brotliCompress);
const gzip = promisify(gzipCompress);
async function compressTree(dir: string): Promise<void> {
  const files = (await readdir(dir, { recursive: true, withFileTypes: true })).filter(
    (e) => e.isFile() && COMPRESSIBLE.test(e.name) && !path.relative(dir, e.parentPath).split(path.sep).some((p) => p.startsWith('.')),
  );
  await Promise.all(
    files.map(async (e) => {
      const file = path.join(e.parentPath, e.name);
      const raw = await readFile(file);
      if (raw.length < 1024) return;
      const [br, gz] = await Promise.all([
        brotli(raw, { params: { [zlib.constants.BROTLI_PARAM_QUALITY]: zlib.constants.BROTLI_MAX_QUALITY, [zlib.constants.BROTLI_PARAM_SIZE_HINT]: raw.length } }),
        gzip(raw, { level: zlib.constants.Z_BEST_COMPRESSION }),
      ]);
      if (br.length < raw.length) await writeFile(`${file}.br`, br);
      if (gz.length < raw.length) await writeFile(`${file}.gz`, gz);
    }),
  );
}
const precompress: Plugin = {
  name: 'tico:precompress',
  apply: 'build',
  writeBundle: { order: 'post', sequential: true, handler: (options) => (options.dir ? compressTree(options.dir) : undefined) },
};

/* The .test.ts files that need a page (a window, a document, storage, an element): they run in jsdom with every
   .test.tsx file. Every other .test.ts runs in plain node, which starts in a fraction of jsdom's time. A new .test.ts
   that reaches for the page fails there with "document is not defined" (or window, localStorage): add it here. */
const domTs = [
  'src/actions/keys.test.ts',
  'src/actions/owners.test.ts',
  'src/actions/screen.test.ts',
  'src/conversation/pageKit.test.ts',
  'src/data/directory.test.ts',
  'src/data/held.test.ts',
  'src/data/held.trace.test.ts',
  'src/data/modulesOff.test.ts',
  'src/data/optimistic.test.ts',
  'src/data/push.test.ts',
  'src/data/recentViews.test.ts',
  'src/desktop/callWindow.test.ts',
  'src/desktop/gates.test.ts',
  'src/desktop/links.test.ts',
  'src/features/calls/session.native.test.ts',
  'src/features/calls/session.test.ts',
  'src/features/calls/session.trace.test.ts',
  'src/features/library/search.test.ts',
  'src/features/settings/signOut.test.ts',
  'src/features/support/errors.test.ts',
  'src/features/task/changes.test.ts',
  'src/features/tasks/listTools.test.ts',
  'src/features/team/queries.test.ts',
  'src/lib/fileCards.test.ts',
  'src/lib/openOver.test.ts',
  'src/live/frame.test.ts',
  'src/live/notices.test.ts',
  'src/live/patch.test.ts',
  'src/live/stream.test.ts',
  'src/live/stream.trace.test.ts',
  'src/live/write.test.ts',
  'src/motion/target.test.ts',
  'src/prefs/prefs.test.ts',
  'src/router.test.ts',
  'src/search/results.test.ts',
  'src/tico/dot/store.test.ts',
  'src/tico/queries.test.ts',
];

export default defineConfig(({ command }) => ({
  /* The app is at / (backend/web_routes.py); its built files stay under /next/, apart from the server's own /assets/.
     The dev server serves everything at /, so a reload of any app address finds the page. */
  base: command === 'build' ? '/next/' : '/',
  plugins: [
    tanstackRouter({ target: 'react', autoCodeSplitting: true }),
    react(),
    babel({ presets: [reactCompilerPreset()] }),
    preloads,
    bootAsset,
    precompress,
  ],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  build: {
    outDir: fileURLToPath(new URL('../build/web', import.meta.url)),
    emptyOutDir: true,
    manifest: true,
    /* The diagram frame (src/kit/Markdown/diagram.ts) is a page of its own, with Mermaid only in its chunks; the
       server finds its files in the manifest (backend/web_routes.py). */
    rolldownOptions: { input: { index: page, 'mermaid-sandbox': sandbox }, output: { codeSplitting } },
    modulePreload: { resolveDependencies: (_file, deps, { hostType }) => (hostType === 'js' ? deps.filter((d) => !firstLoad.has(d)) : deps) },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      // The live stream is long-lived: no timeouts, and nothing in between may hold frames back.
      '/api/v2/events': {
        ...toServer,
        timeout: 0,
        proxyTimeout: 0,
        configure: (proxy) => {
          proxy.on('proxyRes', (res) => {
            res.headers['cache-control'] = 'no-cache, no-transform';
            res.headers['x-accel-buffering'] = 'no';
          });
        },
      },
      // ws: a computer's screen is a websocket under /api
      '/api': { ...toServer, ws: true },
      '/auth': toServer,
      '/assets': toServer,
      '/manifest.webmanifest': toServer,
      '/_tico': toServer,
      '/visuals': toServer,
      '/download': toServer,
      '/public': toServer,
    },
  },
  test: {
    pool: 'threads',
    /* One worker per process: CI already splits the suite across six runners (~44 files each), and under pool: 'threads'
       even two workers contend on the single main Vite/Babel transform server and shared V8 GC, stalling lazy-route
       findBy* reads past setup.ts's 4s timeout (observed in money.test.tsx on run 47729330269). */
    maxWorkers: 1,
    projects: [
      { extends: true, test: { name: 'dom', environment: 'jsdom', include: ['src/**/*.test.tsx', ...domTs], setupFiles: ['./src/test/setup.ts'] } },
      { extends: true, test: { name: 'node', environment: 'node', include: ['src/**/*.test.ts'], exclude: [...configDefaults.exclude, ...domTs] } },
    ],
  },
}));
