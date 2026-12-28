// The Dot's jade may appear only in its own files; the removed amber Late pill and red appear nowhere.
// A goal's green, yellow and red are for goals: a thing that waits on a person is --st-ask, a finished one --st-done.
import { globSync, readFileSync } from 'node:fs';

const RULES: { re: RegExp; ok: RegExp; what: string }[] = [
  { re: /var\(--(dot|dot-hi|dot-lo|on-dot|dot-shadow)\)/, ok: /^src\/(styles\/dot\.css|tico\/dot\/|motion\/)/, what: 'jade (the Dot, its droplets, the Flow mark)' },
  { re: /var\(--warn-(ink|line)\)/, ok: /^$/, what: 'amber (removed Late pill)' },
  { re: /\bpill-warn\b/, ok: /^$/, what: 'the removed Late pill' },
  { re: /var\(--danger-/, ok: /^$/, what: 'red (removed)' },
  // Calendar's Book, Hold and Decline (.cal-out) keep them, and so does the Wave look's preview picture.
  { re: /^(?!\.cal-out ).*var\(--goal-(green|yellow|red)\)/, ok: /^src\/features\/(alignment\/alignment|fleet\/fleet|settings\/ThemePicker)\.css$/, what: "a goal's colour" },
];

let bad = 0;
for (const file of globSync('src/**/*.{css,ts,tsx}')) {
  if (file.startsWith('src/styles/tokens') || file.endsWith('.gen.ts') || file.endsWith('.d.ts')) continue;
  readFileSync(file, 'utf8')
    .split('\n')
    .forEach((line, i) => {
      for (const r of RULES) {
        if (r.re.test(line) && !r.ok.test(file)) {
          bad++;
          console.log(`${file}:${i + 1}: ${r.what} is allowed only in its own file`);
        }
      }
    });
}
process.exit(bad ? 1 : 0);
