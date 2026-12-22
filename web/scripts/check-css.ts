// Guard CSS animations against main-thread layout/paint thrash and unguarded infinite loops, and words against --faint.
import { globSync, readFileSync } from 'node:fs';

const BAD_KEYFRAME_PROP = /\b(width|height|top|left|right|bottom|margin(?:-[a-z]+)?|padding(?:-[a-z]+)?|filter|box-shadow|background-position)\s*:/i;

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '));
}

let bad = 0;

for (const file of globSync('src/**/*.css')) {
  if (file.startsWith('src/styles/tokens')) continue;
  const raw = readFileSync(file, 'utf8');
  const css = stripComments(raw);
  const lines = css.split('\n');

  // 1. Check @keyframes blocks for non-composited layout/paint properties.
  const kfRe = /@keyframes\s+([a-zA-Z0-9_-]+)\s*\{/g;
  let match: RegExpExecArray | null;
  while ((match = kfRe.exec(css)) !== null) {
    const name = match[1];
    let depth = 1;
    let idx = kfRe.lastIndex;
    while (idx < css.length && depth > 0) {
      if (css[idx] === '{') depth++;
      else if (css[idx] === '}') depth--;
      idx++;
    }
    const block = css.slice(kfRe.lastIndex, idx - 1);
    const startLine = css.slice(0, kfRe.lastIndex).split('\n').length;
    block.split('\n').forEach((line, offset) => {
      const hit = BAD_KEYFRAME_PROP.exec(line);
      if (hit) {
        bad++;
        console.log(`${file}:${startLine + offset}: @keyframes ${name} animates non-composited property "${hit[1]}"`);
      }
    });
  }

  // 2. Check `animation: ... infinite` has either `--loop` or a reduced-motion override in the file.
  const hasReducedMotion = /prefers-reduced-motion\s*:\s*reduce|data-motion="off"/.test(css);
  lines.forEach((line, i) => {
    if (/\banimation(?:-iteration-count)?\s*:[^;{}]*\binfinite\b/i.test(line) && !/--loop\b/.test(line) && !hasReducedMotion) {
      bad++;
      console.log(`${file}:${i + 1}: infinite animation without --loop or reduced-motion override`);
    }
  });

  // 3. --faint is for marks (3 to 1, styles/tokens.css): a rule that sizes type is about words, and those need --muted.
  for (const rule of css.matchAll(/\{[^{}]*\}/g)) {
    if (!/font-size\s*:/.test(rule[0]) || !/(?<![-\w])color\s*:\s*var\(--faint\)/.test(rule[0])) continue;
    bad++;
    console.log(`${file}:${css.slice(0, rule.index).split('\n').length}: words in --faint are too light to read; use --muted`);
  }
}

process.exit(bad ? 1 : 0);
