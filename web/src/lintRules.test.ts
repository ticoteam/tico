import { ESLint } from 'eslint';
import { expect, it } from 'vitest';

/* A later eslint.config.js block replaces a rule entirely, so an exemption for one global can drop the bans beside it. */
it('lib/decode.ts may call decodeURIComponent and still may not call the server', async () => {
  const code = [
    'export const a = (s: string) => decodeURIComponent(s) + decodeURI(s);',
    "export const b = () => fetch('/x');",
    "export const c = () => window.fetch('/x');",
    "export const d = () => globalThis.fetch('/x');",
  ].join('\n');
  // these rules read no types, and loading the project for them takes seconds
  const eslint = new ESLint({
    overrideConfig: { languageOptions: { parserOptions: { projectService: false } } },
    ruleFilter: ({ ruleId }) => ruleId.startsWith('no-restricted-'),
  });
  const [result] = await eslint.lintText(code, { filePath: 'src/lib/decode.ts' });
  expect(result?.messages.map((m) => [m.line, m.ruleId])).toEqual([
    [2, 'no-restricted-globals'],
    [3, 'no-restricted-properties'],
    [4, 'no-restricted-properties'],
  ]);
}, 30_000);
