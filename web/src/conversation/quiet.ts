import { dayKey } from './dates';
import type { ChatMessage } from './types';

/* Tico's own chat reads quieter (paradigms: a row is a mark and a line):
   - a routine report, a short line Tico sends that answers nothing the person said, is a quiet event row: the done
     tick, its words, and the words after its first ": " faint (`reportsQuiet`);
   - a past day of nothing but those rows and Tico's other ✓ lines folds to one line, "<day>  N updates", that opens
     in place (`foldQuietDays`). A day the person wrote in stays open, and today never folds.
   Nothing marks a report on the server: what answers nothing, said in one plain line, is one. The rule errs to the
   message: a line that asks, names someone, links anywhere, carries anything, or says something went wrong is never
   a row, so it never folds away either. */

/** A message's own row in the list (Conversation's `msg` item). */
type MsgItem = { k: 'msg'; key: string; m: ChatMessage };
/** A day break (Conversation's `day` item); the "New" line (`isNew`) is never folded away. */
type DayItem = { k: 'day'; key: string; label: string; isNew: boolean };

/** One quiet report: its words and, after its first ": ", the faint rest. Keyed as its message is, so a jump to it lands. */
export interface Report {
  k: 'report';
  key: string;
  m: ChatMessage;
  /** The first of its run: it says who and when over its line. */
  lead: boolean;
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
/** Words with a link, a file's ref, a list, code or emphasis keep the message: a row draws plain words only. */
const RICH = /[[\]`*_#|<>~]|https?:|www\.|\bfile-[0-9a-f]|\n/i;
/** Words that want the person's eyes keep the message: a question, a shout, a mention (or an address), words to them,
    and words that say something failed, is held or is at risk. A row is for what is done and needs nothing. */
const WANTS_EYES =
  /[?!@]|\b(you|your|yours|please|fail\w*|errors?|warn\w*|unable|cannot|can['’]?t|could\s?n['’]?t|could not|did\s?n['’]?t|did not|won['’]?t|not sent|blocked|stuck|held|urgent\w*|overdue|late|denied|refused|rejected|declined|expired|timed out|broken?|outage|lost|missing|wrong|problems?|risks?|alerts?|attention|waits?|waiting|approv\w*|confirm\w*|decide|decision)\b/i;
/** The marks a plain line may carry in its `refs`: the server's own notes, none of them drawn. Anything else it holds
    (a task, a card, a file, a call, a report back) keeps the message. */
const PLAIN_REFS = new Set(['turn_id', 'by_run', 'from_page', 'rule', 'assistant', 'quiet', 'no_mentions']);

const holds = (v: unknown) => v != null && v !== false && v !== '' && !(Array.isArray(v) && !v.length);

/** Whether `m` reads as one plain line: words only, short, with nothing a message row draws besides them and nothing
    in them that wants the person's eyes. */
export function plainLine(m: ChatMessage): boolean {
  const body = (m.body ?? '').trim();
  // only what the server keeps: a page's intro or a line drawn here (no seq) is never a report
  if (typeof m.seq !== 'number' || !body || body.length > LINE || RICH.test(body) || WANTS_EYES.test(body)) return false;
  if (m.deleted || m.pending || m.hidden || m.in_reply_to || m.reply_to || m.run || m.rule_breaks?.length || m.approval) return false;
  // only what is said ("say", backend/hubdb.py MESSAGE_KINDS): a notice, a steer, an approval or an update is its own thing
  if (m.kind && m.kind !== 'say') return false;
  const r: unknown = m.refs;
  return !r || typeof r !== 'object' || Object.entries(r).every(([k, v]) => PLAIN_REFS.has(k) || !holds(v));
}

/** A report's words: the part before its first ": " and the faint rest, the end's full stop left off. */
export function reportWords(body: string): { text: string; detail: string } {
  const line = body.trim().replace(/\.$/, '');
  const at = line.indexOf(': ');
  return at > 0 ? { text: line.slice(0, at), detail: line.slice(at + 2) } : { text: line, detail: '' };
}

/** The list with each of Tico's plain lines that answers nothing the person said as a `report` row (`lead`: the first
    of its run, which says who and when). Once the person writes, Tico's messages that day are its answers and stay
    messages; a new day starts afresh, unless what they wrote is still unanswered: an answer that comes after midnight
    is an answer. A message right after a report starts its own run, so its author line shows. */
export function reportsQuiet<T extends Base>(items: readonly T[], me: string | undefined): (T | Report)[] {
  let asked = false;
  let answered = false;
  let after = false;
  return items.map((it) => {
    if (it.k === 'day' && !(it as Partial<DayItem>).isNew && answered) asked = false;
    if (it.k !== 'msg') {
      // anything between two reports (a day, a ✓ line) starts the run again
      after = false;
      return it;
    }
    const was = after;
    after = false;
    const { m } = it as unknown as MsgItem;
    const tico = !!m.sender_id && m.sender_id !== me && !m.sender_id.startsWith('human:');
    // a message an ask hangs on is never a row: its answers sit under its words
    if (tico && !asked && !(it as { ask?: unknown }).ask && plainLine(m)) {
      after = true;
      return { k: 'report' as const, key: it.key, m, lead: !was, ...reportWords(m.body ?? '') };
    }
    if (tico) answered = true;
    else {
      asked = true;
      answered = false;
    }
    return was && (it as { cont?: boolean }).cont ? { ...it, cont: false } : it;
  });
}

/** The rows a quiet day may hold: reports, Tico's ✓ lines and a day's done group. A line that says Tico could not do
    something (a fault) and a group of notices are not quiet: their day stays open. */
const quietRow = (it: Base) =>
  it.k === 'report' || (it.k === 'did' && !(it as { fault?: boolean }).fault) || (it.k === 'group' && (it as { group?: { kind?: string } }).group?.kind === 'done');

/** A list's days: each real day break (never the "New" line) with the rows up to the next, and whether the day folds:
    a past day of quiet rows alone. Rows before the first break are a day of their own that never folds. */
function daysOf<T extends Base>(items: readonly T[], now: Date): { head: T | null; body: T[]; folds: boolean }[] {
  // a day break's key is `day:<dayKey>`, and `day:<dayKey>:<n>` for a day met again (rows out of time order)
  const today = `day:${dayKey(now.toISOString())}`;
  const isBreak = (it: Base) => it.k === 'day' && !(it as Partial<DayItem>).isNew;
  const out: { head: T | null; body: T[]; folds: boolean }[] = [];
  for (const it of items) {
    if (isBreak(it)) out.push({ head: it, body: [], folds: it.key !== today && !it.key.startsWith(`${today}:`) });
    else if (out.length) out.at(-1)!.body.push(it);
    else out.push({ head: null, body: [it], folds: false });
  }
  // the "New" line inside keeps the day open (it is not a quiet row)
  for (const d of out) d.folds = d.folds && d.body.length > 0 && d.body.every(quietRow);
  return out;
}

const foldKey = (head: Base) => `quiet:${head.key}`;

/** The list with each past day of quiet rows alone as one `quiet-day` line in place of its break: folded, its rows left
    out; open (`open`, or holding the row `keep` names: a link to it), its rows follow it. Today, a day with anything
    else in it, and one with the "New" line stay as they are. */
export function foldQuietDays<T extends Base>(items: readonly T[], open: (key: string) => boolean, keep?: string | null, now = new Date()): (T | QuietDay)[] {
  return daysOf(items, now).flatMap(({ head, body, folds }): (T | QuietDay)[] => {
    if (!head) return body;
    if (!folds) return [head, ...body];
    const key = foldKey(head);
    const shown = open(key) || (!!keep && body.some((it) => it.key === keep));
    const line: QuietDay = { k: 'quiet-day', key, label: (head as unknown as DayItem).label, n: body.length, open: shown };
    return shown ? [line, ...body] : [line];
  });
}

/** The folded day (its `quiet-day` key) that holds the row `key`, so a jump to that row can open it; null when the row
    is not in a day that folds. */
export function quietDayOf<T extends Base>(items: readonly T[], key: string, now = new Date()): string | null {
  const day = daysOf(items, now).find((d) => d.folds && d.body.some((it) => it.key === key));
  return day?.head ? foldKey(day.head) : null;
}
