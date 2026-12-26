// Lint rules, including the import boundaries from architecture.md 2. A folder imports another folder only through
// what that folder exports; anything else is a lint error, not a review comment.
import js from '@eslint/js';
import tanstackQuery from '@tanstack/eslint-plugin-query';
import { defineConfig } from 'eslint/config';
import reactHooks from 'eslint-plugin-react-hooks';
import globals from 'globals';
import tseslint from 'typescript-eslint';

// Only these files talk to the server or build queries; everything else asks them.
const SERVER_FILES = ['src/api/**', 'src/data/**', 'src/live/**', 'src/*/queries.ts', 'src/features/*/queries.ts'];

// A later flat-config block replaces a rule entirely, so each folder's list repeats the shared part.
const SHARED = [
  { regex: '^\\.\\./', message: 'Import through the @/ alias, not ../' },
  // routing.ts: what loads before a page's code (address checks, first reads, the shell's counts), never a component;
  // exports.ts: the rest; pages.ts: a feature's pages kept apart from the exports the first load needs (calls). The
  // first load carries only the routing files, so a page's code comes with its route.
  { regex: '^@/features/[^/]+/(?!exports$|routing$|pages$)', message: 'Use a feature only through its exports.ts, routing.ts or pages.ts' },
];
const SHARED_PATHS = [
  {
    name: 'react',
    importNames: ['lazy'],
    message: 'Use lazyRetry from @/kit/lazyRetry so chunk-load errors after a deploy recover instead of breaking the page',
  },
];
const banPatterns = (...rules) => ({
  'no-restricted-imports': [
    'error',
    {
      patterns: [...SHARED, ...rules.map(([regex, message]) => ({ regex, message }))],
    },
  ],
});
const ban = (...rules) => ({
  'no-restricted-imports': [
    'error',
    {
      paths: SHARED_PATHS,
      patterns: [...SHARED, ...rules.map(([regex, message]) => ({ regex, message }))],
    },
  ],
});

const NO = (area, why) => [`^@/${area}(/|$)`, why];
const KIT_BANS = [
  ...['data', 'api', 'actions', 'features', 'live', 'shell', 'tico', 'routes'].map((a) => NO(a, 'The kit draws; it knows no data or app')),
  ['^@tanstack/react-router(/|$)', 'The kit links through kit/Link; main.tsx gives it the router'],
];

// Shared globals/syntax/properties spread into every block that configures the same rule (flat config replaces per block).
const SHARED_GLOBALS = [
  {
    name: 'decodeURIComponent',
    message: 'Use decodePart or decodePartOrEmpty from @/lib/decode so malformed % escapes never throw URIError',
  },
  {
    name: 'decodeURI',
    message: 'Use decodePart or decodePartOrEmpty from @/lib/decode so malformed % escapes never throw URIError',
  },
];
const SHARED_SYNTAX = [
  {
    selector:
      "LogicalExpression[operator='&&'] > JSXElement[openingElement.name.name=/^(Dialog|Popover|Menu)$/]:has(> JSXOpeningElement > JSXAttribute[name.name='open']):not(:has(> JSXOpeningElement > JSXAttribute[name.name='trigger']))",
    message: 'Pass `open={cond}` to Dialog/Popover/Menu instead of conditional unmount (`cond && <Dialog open .../>`) so exit transitions and focus restore work',
  },
  {
    selector: "CallExpression[callee.property.name='resetQueries'][arguments.length=0]",
    message: 'Do not call argument-less queryClient.resetQueries() (wipes the entire cache); invalidate specific keys or pass { queryKey, exact: true }',
  },
];
const SHARED_PROPS = [
  {
    object: 'navigator',
    property: 'clipboard',
    message: 'Use copyText from @/lib/clipboard so unavailable or refused clipboard writes never throw',
  },
  {
    object: 'React',
    property: 'lazy',
    message: 'Use lazyRetry from @/kit/lazyRetry so chunk-load errors after a deploy recover instead of breaking the page',
  },
];

export default defineConfig(
  { ignores: ['node_modules/', 'dist/', '.tanstack/', 'src/routeTree.gen.ts', 'src/api/schema.d.ts'] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  reactHooks.configs.flat.recommended,
  {
    languageOptions: { globals: globals.browser },
    rules: {
      '@typescript-eslint/no-unused-vars': ['error', { argsIgnorePattern: '^_', varsIgnorePattern: '^_' }],
      '@typescript-eslint/consistent-type-imports': 'error',
      ...ban(),
    },
  },
  // Type-aware async and runtime bug rules on production TypeScript.
  {
    files: ['src/**/*.{ts,tsx}'],
    ignores: ['**/*.test.ts', '**/*.test.tsx', 'src/test/**'],
    plugins: {
      '@tanstack/query': tanstackQuery,
    },
    languageOptions: {
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    rules: {
      '@tanstack/query/exhaustive-deps': 'error',
      '@typescript-eslint/await-thenable': 'error',
      '@typescript-eslint/no-floating-promises': 'error',
      '@typescript-eslint/no-for-in-array': 'error',
      '@typescript-eslint/no-implied-eval': 'error',
      '@typescript-eslint/no-misused-promises': ['error', { checksVoidReturn: { attributes: false } }],
      '@typescript-eslint/restrict-plus-operands': 'error',
      '@typescript-eslint/return-await': ['error', 'error-handling-correctness-only'],
      '@typescript-eslint/switch-exhaustiveness-check': ['error', { considerDefaultExhaustiveForUnions: true }],
    },
  },
  // Type-aware async bug rules on TypeScript tests.
  {
    files: ['src/**/*.test.ts', 'src/**/*.test.tsx', 'src/test/**/*.{ts,tsx}'],
    languageOptions: {
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    rules: {
      '@typescript-eslint/await-thenable': 'error',
      '@typescript-eslint/no-floating-promises': 'error',
    },
  },
  {
    files: ['src/**/*.{ts,tsx}'],
    ignores: ['**/*.test.*', 'src/lib/decode.ts'],
    rules: {
      'no-restricted-globals': ['error', ...SHARED_GLOBALS],
      'no-restricted-properties': ['error', ...SHARED_PROPS],
      'no-restricted-syntax': ['error', ...SHARED_SYNTAX],
    },
  },
  {
    files: ['src/lib/decode.ts'],
    rules: {
      'no-restricted-properties': ['error', ...SHARED_PROPS],
      'no-restricted-syntax': ['error', ...SHARED_SYNTAX],
    },
  },
  { files: ['scripts/**', 'vite.config.ts', '*.config.js', 'e2e/**', 'parity/**'], languageOptions: { globals: globals.node } },
  { files: ['public/boot.js'], languageOptions: { sourceType: 'script' } },
  { files: ['public/sw.js'], languageOptions: { sourceType: 'script', globals: globals.serviceworker } },

  // No fetch and no inline query outside the server files.
  {
    files: ['src/**/*.{ts,tsx}'],
    ignores: [...SERVER_FILES, '**/*.test.*', 'src/lib/decode.ts'],
    rules: {
      'no-restricted-globals': [
        'error',
        ...SHARED_GLOBALS,
        { name: 'fetch', message: 'Call the server from src/api or a feature’s queries.ts' },
      ],
      'no-restricted-properties': [
        'error',
        ...SHARED_PROPS,
        { object: 'window', property: 'fetch', message: 'Call the server from src/api or a feature’s queries.ts' },
        { object: 'globalThis', property: 'fetch', message: 'Call the server from src/api or a feature’s queries.ts' },
      ],
      'no-restricted-syntax': [
        'error',
        ...SHARED_SYNTAX,
        {
          selector:
            'CallExpression[callee.name=/^use(Suspense)?(Infinite)?Query$/] > ObjectExpression.arguments:first-child > Property[key.name=/^query(Key|Fn)$/]',
          message: 'Build query options in data/ or the feature’s queries.ts and pass them in',
        },
      ],
    },
  },

  // The boundaries table.
  {
    files: ['src/routes/**'],
    // the root route is the shell's wiring: it starts the stream and mounts the action layer
    ignores: ['src/routes/__root.tsx'],
    rules: ban(NO('api', 'Routes load through data/ or a feature'), NO('live', 'Routes do not open the stream'), NO('actions', 'Routes do not run actions')),
  },
  {
    files: ['src/features/**'],
    rules: ban(
      ['^@/live(?!/follow$)', 'Features use live only through @/live/follow'],
      NO('shell', 'Features do not reach into the shell'),
      ['^@/actions/(?!run$|types$)', 'Features use actions only through run and types'],
      ['^@/tico(?!/dot$)(/|$)', 'Features reach Tico only through @/tico/dot'],
    ),
  },
  {
    files: ['src/kit/**'],
    rules: ban(...KIT_BANS),
  },
  {
    // The screen parts every page shares: kit, data, live, actions and motion below them, never a route or a feature.
    files: ['src/conversation/**', 'src/search/**', 'src/pagekinds/**'],
    rules: ban(NO('routes', 'Routes sit above the screen parts')),
  },
  {
    files: ['src/data/**'],
    rules: ban(...['features', 'kit', 'shell', 'tico', 'actions', 'routes', 'live'].map((a) => NO(a, 'data/ is below the screens and the stream'))),
  },
  {
    files: ['src/live/**'],
    rules: ban(...['features', 'kit', 'shell', 'tico', 'actions', 'routes'].map((a) => NO(a, 'live/ is below the screens'))),
  },
  {
    files: ['src/actions/**'],
    // Actions fold sheets (@/shell) and fly from the Dot (@/tico/dot); they never draw.
    rules: ban(...['features', 'kit', 'routes'].map((a) => NO(a, 'Actions are below the screens'))),
  },
  {
    files: ['src/lib/**'],
    rules: ban(['^@/(?!lib/)', 'lib/ imports only lib/'], ['^react(-dom)?(/|$)', 'lib/ is plain functions, no React']),
  },
  {
    files: ['src/kit/lazyRetry.ts'],
    rules: banPatterns(...KIT_BANS),
  },
);
