import type { Letter } from '@/features/threads/routing';
import type { InboxItem } from './queries';
import { composeRules, parseRules } from './RulesSheet';

const QUOTE_SPLIT = [
  /^\s*On\s+.{4,200}wrote:\s*$/i,
  /^\s*-{2,}\s*Original Message\s*-{2,}\s*$/i,
  /^\s*-{2,}\s*Forwarded message\s*-{2,}\s*$/i,
  /^\s*From:\s+.+$/i,
];

/** Maximum Inbox Rules length enforced by the backend (`backend/inbox.py` RULES_MAX). */
export const RULES_MAX = 4000;

/** Split a plain-text email body into its fresh message (`main`) and trailing quoted reply history (`quoted`).
    Inline quotes followed by new paragraphs stay in `main`; only trailing quote blocks or reply-header splits fold. */
export function splitQuotedMail(raw: string): { main: string; quoted: string } {
  const text = (raw ?? '').replace(/\r\n/g, '\n');
  if (!text.trim()) return { main: '', quoted: '' };
  const lines = text.split('\n');

  // 1. Standard reply/forward delimiter ("On ... wrote:", 2-line wrapped Gmail "On ...\nwrote:",
  //    "-----Original Message-----", Outlook "From: ... Sent:/Date:")
  for (let i = 1; i < lines.length; i++) {
    const line = lines[i] ?? '';
    const nextLine = lines[i + 1] ?? '';
    if (QUOTE_SPLIT[0]!.test(line) || QUOTE_SPLIT[1]!.test(line) || QUOTE_SPLIT[2]!.test(line)) {
      const main = lines.slice(0, i).join('\n').trimEnd();
      const quoted = lines.slice(i).join('\n').trim();
      if (main && quoted) return { main, quoted };
    }
    if (/^\s*On\s+.{4,160}$/i.test(line) && /^\s*wrote:\s*$/i.test(nextLine)) {
      const main = lines.slice(0, i).join('\n').trimEnd();
      const quoted = lines.slice(i).join('\n').trim();
      if (main && quoted) return { main, quoted };
    }
    if (
      QUOTE_SPLIT[3]!.test(line) &&
      i + 1 < lines.length &&
      (/^\s*(Sent|Date):\s+/i.test(nextLine) || (line.includes('@') && /^\s*To:\s+/i.test(nextLine)))
    ) {
      const main = lines.slice(0, i).join('\n').trimEnd();
      const quoted = lines.slice(i).join('\n').trim();
      if (main && quoted) return { main, quoted };
    }
  }

  // 2. Trailing block of `>` quoted lines (at least 2 quoted lines at the end of the message)
  let end = lines.length - 1;
  while (end >= 0 && !(lines[end] ?? '').trim()) end--;
  let start = end;
  let quoteLines = 0;
  while (start >= 0) {
    const trimmed = (lines[start] ?? '').trim();
    if (!trimmed) {
      start--;
      continue;
    }
    if (trimmed.startsWith('>')) {
      quoteLines++;
      start--;
      continue;
    }
    break;
  }
  const splitAt = start + 1;
  if (quoteLines >= 2 && splitAt > 0) {
    const main = lines.slice(0, splitAt).join('\n').trimEnd();
    const quoted = lines.slice(splitAt).join('\n').trim();
    if (main && quoted) return { main, quoted };
  }

  return { main: text.trimEnd(), quoted: '' };
}

/** True when a Gmail message in a thread is an unsent draft. */
export const isDraftLetter = (l: Letter): boolean => !!(l.draft_id || l.labels?.includes('DRAFT'));

/** The newest unsent Gmail draft in a thread that has a `draft_id` and non-empty body, or null. */
export function findThreadDraft(letters: readonly Letter[] | undefined): Letter | null {
  if (!letters?.length) return null;
  for (let i = letters.length - 1; i >= 0; i--) {
    const l = letters[i]!;
    if (isDraftLetter(l) && l.draft_id && (l.body ?? l.snippet ?? '').trim()) return l;
  }
  return null;
}

/** Sent/received letters of a mail thread, excluding unsent Gmail drafts (those appear in ReplyBar). */
export function receivedLetters(letters: readonly Letter[] | undefined): Letter[] {
  if (!letters?.length) return [];
  return letters.filter((l) => !isDraftLetter(l));
}

/** Extract an email address from a From header like `"Dana Ruiz <dana@acme.example>"`. */
function extractEmail(header: string | undefined): string {
  const raw = (header ?? '').trim();
  const angle = /<([^>\s]+@[^>\s]+)>/.exec(raw);
  if (angle?.[1]) return angle[1].toLowerCase();
  const bare = /([^\s<]+@[^\s>]+)/.exec(raw);
  return bare?.[1]?.toLowerCase() ?? '';
}

/** Build a clean, concise plain-English rule line for 1-click "Show these" (Prioritize) or "Hide similar" (Hide). */
export function ruleCueForItem(item: InboxItem, kind: 'show' | 'hide'): string {
  const verb = kind === 'show' ? 'Always show' : 'Hide';
  if (item.lane === 'mail') {
    const addr = extractEmail(item.sender);
    if (addr) return `${verb} emails from ${addr}`;
    const sub = (item.subject || item.title || '').trim().slice(0, 80);
    return sub ? `${verb} emails about "${sub}"` : `${verb} similar emails`;
  }
  const title = (item.title || '').trim().slice(0, 80);
  if (item.lane === 'threads') return title ? `${verb} threads like "${title}"` : `${verb} similar threads`;
  return title ? `${verb} tasks like "${title}"` : `${verb} similar tasks`;
}

/** Append a rule line under `prioritize` or `hide` without duplicating an existing identical line. */
export function appendRuleLine(currentRules: string, part: 'prioritize' | 'hide', line: string): string {
  const clean = line.trim();
  if (!clean) return currentRules;
  const parsed = parseRules(currentRules);
  const existing = parsed[part]
    .split(/\r?\n/)
    .map((l) => l.trim().toLowerCase())
    .filter(Boolean);
  if (existing.includes(clean.toLowerCase())) return currentRules;
  const next = parsed[part].trim() ? `${parsed[part].trim()}\n${clean}` : clean;
  return composeRules({ ...parsed, [part]: next });
}
