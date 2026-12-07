import { dayKey } from './dates';
import type { ChatMessage } from './types';

/* Tico's own chat reads quieter (paradigms: a row is a mark and a line):
   - a routine report, a short line Tico sends that answers nothing the person said that day, is a quiet event row: the
     done tick, its words, and the words after its first ": " faint (`reportsQuiet`);
   - a past day of nothing but those rows and Tico's other ✓ lines folds to one line, "<day>  N updates", that opens
     in place (`foldQuietDays`). A day the person wrote in stays open, and today never folds.
   Nothing marks a report on the server: what answers nothing, said in one plain line, is one. */

/** A message's own row in the list (Conversation's `msg` item). */
type MsgItem = { k: 'msg'; key: string; m: ChatMessage };
/** A day break (Conversation's `day` item); the "New" line (`isNew`) is never folded away. */
type DayItem = { k: 'day'; key: string; label: string; isNew: boolean };

/** One quiet report: its words and, after its first ": ", the faint rest. Keyed as its message is, so a jump to it lands. */
export interface Report {
  k: 'report';
  key: string;
  m: ChatMessage;
  text: string;
  detail: string;
}

/** A past day's line: its day's words, how many rows it holds, and whether they show under it. */
export interface QuietDay {
  k: 'quiet-day';
  key: string;
  label: string;
  n: number;
  open: boolean;
}

type Base = { k: string; key: string };

/** The longest line that is still one quiet row. */
const LINE = 160;
/** Words with a link, a list, code or emphasis keep the message: a row draws plain words only. */
const RICH = /[[\]`*_#|<>]|https?:|\n/;

/** Whether `m` reads as one plain line: words only, short, with nothing a message row draws besides them. */
export function plainLine(m: ChatMessage): boolean {
  const body = (m.body ?? '').trim();
  // only what the server keeps: a page's intro or a line drawn here (no seq) is never a report
  if (typeof m.seq !== 'number' || !body || body.length > LINE || RICH.test(body)) return false;
  if (m.deleted || m.pending || m.hidden || m.in_reply_to || m.run || m.rule_breaks?.length || m.approval) return false;
  const r = m.refs;
  return !r?.attachments?.length && !r?.action && !r?.did && !r?.fault && !r?.slack && !r?.shows && !r?.asks && !r?.via;
}

/** A report's words: the part before its first ": " and the faint rest, the end's full stop left off. */
export function reportWords(body: string): { text: string; detail: string } {
  const line = body.trim().replace(/\.$/, '');
  const at = line.indexOf(': ');
  return at > 0 ? { text: line.slice(0, at), detail: line.slice(at + 2) } : { text: line, detail: '' };
}

/** The list with each of Tico's plain lines that answers nothing the person said that day as a `report` row. Once the
    person writes, Tico's messages that day are its answers and stay messages; a new day starts afresh. A message right
    after a report starts its own run, so its author line shows. */
export function reportsQuiet<T extends Base>(items: readonly T[], me: string | undefined): (T | Report)[] {
  let asked = false;
  let after = false;
  return items.map((it) => {
    if (it.k === 'day' && !(it as Partial<DayItem>).isNew) asked = false;
    if (it.k !== 'msg') return it;
    const was = after;
    after = false;
    const { m } = it as unknown as MsgItem;
    const tico = !!m.sender_id && m.sender_id !== me && !m.sender_id.startsWith('human:');
    if (tico && !asked && plainLine(m)) {
      after = true;
      return { k: 'report' as const, key: it.key, m, ...reportWords(m.body ?? '') };
    }
    if (!tico) asked = true;
    return was && (it as { cont?: boolean }).cont ? { ...it, cont: false } : it;
  });
}

/** The rows a quiet day may hold: reports, Tico's ✓ lines and a day's groups. */
const QUIET = new Set(['report', 'did', 'group']);

/** The list with each past day of quiet rows alone as one `quiet-day` line in place of its break: folded, its rows left
    out; open (`open`, or holding the row `keep` names: a link to it), its rows follow it. Today, a day with anything
    else in it, and one with the "New" line stay as they are. */
export function foldQuietDays<T extends Base>(items: readonly T[], open: (key: string) => boolean, keep?: string | null, now = new Date()): (T | QuietDay)[] {
  const today = `day:${dayKey(now.toISOString())}`;
  const isBreak = (it: Base) => it.k === 'day' && !(it as Partial<DayItem>).isNew;
  const out: (T | QuietDay)[] = [];
  let i = 0;
  while (i < items.length) {
    const head = items[i]!;
    if (!isBreak(head)) {
      out.push(head);
      i++;
      continue;
    }
    // to the next day break; the "New" line inside keeps the day open (it is not a quiet row)
    let end = i + 1;
    while (end < items.length && !isBreak(items[end]!)) end++;
    const body = items.slice(i + 1, end);
    // a day break's key is `day:<dayKey>`
    if (head.key !== today && body.length && body.every((it) => QUIET.has(it.k))) {
      const key = `quiet:${head.key}`;
      const shown = open(key) || (!!keep && body.some((it) => it.key === keep));
      out.push({ k: 'quiet-day', key, label: (head as unknown as DayItem).label, n: body.length, open: shown });
      if (shown) out.push(...body);
    } else out.push(...items.slice(i, end));
    i = end;
  }
  return out;
}
