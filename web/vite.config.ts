import { fileURLToPath } from 'node:url';
import babel from '@rolldown/plugin-babel';
import { tanstackRouter } from '@tanstack/router-plugin/vite';
import react, { reactCompilerPreset } from '@vitejs/plugin-react';
import type { Plugin } from 'vite';
import { configDefaults, defineConfig } from 'vitest/config';

const server = 'http://127.0.0.1:8765';
// The server refuses writes from another origin; through the proxy the page's writes come from the server's own.
const toServer = { target: server, changeOrigin: false, headers: { origin: server } };

/* What the page preloads. The page itself: only the entry's own imports; the browser finds the next level as those
   arrive. A later page's code: only what the first load did not already bring. Preloading more gained nothing, and
   WebKit then reports each extra one as "preloaded but not used" on every later visit (run 3). */
const page = fileURLToPath(new URL('./index.html', import.meta.url));
const firstLoad = new Set<string>();
const entryImports = new Set<string>();
const preloads: Plugin = {
  name: 'tico:preloads',
  apply: 'build',
  generateBundle: {
    order: 'pre',
    handler(_options, bundle) {
      firstLoad.clear();
      entryImports.clear();
      const chunks = Object.values(bundle).flatMap((c) => (c.type === 'chunk' ? [c] : []));
      const entry = chunks.find((c) => c.isEntry && c.facadeModuleId === page);
      if (!entry) this.warn('no entry chunk for index.html: its preloads are left as Vite wrote them');
      for (const f of entry?.imports ?? []) entryImports.add(f);
      const walk = (file: string) => {
        if (firstLoad.has(file)) return;
        firstLoad.add(file);
        for (const f of chunks.find((c) => c.fileName === file)?.imports ?? []) walk(f);
      };
      if (entry) walk(entry.fileName);
    },
  },
  transformIndexHtml: {
    order: 'post',
    handler: (html, { filename }) =>
      entryImports.size && filename === page
        ? html.replace(/[ \t]*<link rel="modulepreload"[^>]*href="\/next\/([^"]+)"[^>]*>\n?/g, (tag, file: string) => (entryImports.has(file) ? tag : ''))
        : html,
  },
};

/* The .test.ts files that need a page (a window, a document, storage, an element): they run in jsdom with every
   .test.tsx file. Every other .test.ts runs in plain node, which starts in a fraction of jsdom's time. A new .test.ts
   that reaches for the page fails there with "document is not defined" (or window, localStorage): add it here. */
const domTs = [
  'src/actions/keys.test.ts',
  'src/actions/owners.test.ts',
  'src/actions/run.test.ts',
  'src/actions/screen.test.ts',
  'src/conversation/pageKit.test.ts',
  'src/data/directory.test.ts',
  'src/data/held.test.ts',
  'src/data/held.trace.test.ts',
  'src/data/modulesOff.test.ts',
  'src/data/optimistic.test.ts',
  'src/data/recentViews.test.ts',
  'src/desktop/callWindow.test.ts',
  'src/desktop/gates.test.ts',
  'src/desktop/links.test.ts',
  'src/features/calls/session.native.test.ts',
  'src/features/calls/session.test.ts',
  'src/features/calls/session.trace.test.ts',
  'src/features/library/search.test.ts',
  'src/features/money/ledger.test.ts',
  'src/features/settings/signOut.test.ts',
  'src/features/start/signOut.test.ts',
  'src/features/support/errors.test.ts',
  'src/features/task/changes.test.ts',
  'src/features/tasks/listTools.test.ts',
  'src/features/team/queries.test.ts',
  'src/lib/fileCards.test.ts',
  'src/lib/openOver.test.ts',
  'src/lib/tab.test.ts',
  'src/live/frame.test.ts',
  'src/live/notices.test.ts',
  'src/live/patch.test.ts',
  'src/live/stream.test.ts',
  'src/live/stream.trace.test.ts',
  'src/live/write.test.ts',
  'src/motion/flight.test.ts',
  'src/motion/laser.test.ts',
  'src/motion/target.test.ts',
  'src/prefs/prefs.test.ts',
  'src/prefs/shown.test.ts',
  'src/prefs/theme.test.ts',
  'src/router.test.ts',
  'src/search/results.test.ts',
  'src/shell/memory.test.ts',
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
  ],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  build: {
    outDir: fileURLToPath(new URL('../build/web', import.meta.url)),
    emptyOutDir: true,
    manifest: true,
    /* The diagram frame (src/kit/Markdown/diagram.ts) is a page of its own, with Mermaid only in its chunks; the
       server finds its files in the manifest (backend/web_routes.py). */
    rolldownOptions: { input: { index: page, 'mermaid-sandbox': fileURLToPath(new URL('./mermaid-sandbox.html', import.meta.url)) } },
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
      '/_tico': toServer,
      '/visuals': toServer,
      '/download': toServer,
      '/public': toServer,
    },
  },
  test: {
    pool: 'threads',
    /* Two, on CI and here alike. CI splits the suite across six four-core runners, and a third or fourth worker there
       starves the transform and garbage collection the tests wait on, so findBy and test timeouts fire under load; on
       a shared computer two leaves room for everything else. */
    maxWorkers: 2,
    projects: [
      { extends: true, test: { name: 'dom', environment: 'jsdom', include: ['src/**/*.test.tsx', ...domTs], setupFiles: ['./src/test/setup.ts'] } },
      { extends: true, test: { name: 'node', environment: 'node', include: ['src/**/*.test.ts'], exclude: [...configDefaults.exclude, ...domTs] } },
    ],
  },
}));
