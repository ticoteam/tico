import type { ChatMessage, StreamLine } from '@/conversation';
import type { HistoryEvent } from './Delegated';
import { tabLabel } from './model';
import type { TaskData } from './queries';
import { questionLine } from './waits';

/* What a task's Comments draws of its history (task.events) among the messages: R3 event lines (done, closed,
   reopened, a handoff, an answer given) and R4 bundles (an agent's files, links, sub-tasks and merge-queue failures
   between two messages). Stage moves alone, snoozes, label and field edits stay silent. The Conversation draws only
   the lines inside the loaded messages' time (placedOf). */

/** A history row with the fields Comments reads that the contract leaves untyped. */
export type StreamEvent = HistoryEvent & { old?: string | null; note?: string | null };

/** A name for an actor id: theirs, else what they are. */
export type NameOf = (actor: string | null | undefined) => string;

/** Who did something by another's hand, said after the line ("via Slack"). */
const VIA: Record<string, string> = {
  assistant: 'Assistant',
  botops: 'Agent Ops',
  'tools-owner': 'Tools Owner',
  token: 'API',
  slack: 'Slack',
  report_manager: 'manager',
};
const viaWords = (via: string | null | undefined) => (via && Object.hasOwn(VIA, via) ? ` · via ${VIA[via]}` : '');

const timeOf = (iso: string | null | undefined) => {
  const t = Date.parse(iso ?? '');
  return Number.isNaN(t) ? null : t;
};

/** R3 for one history row, or null when Comments keeps it silent. */
export function eventLine(e: StreamEvent, name: NameOf, me: string | undefined): Omit<StreamLine, 'key' | 'at'> | null {
  const by = (actor: string | null | undefined) => (actor && actor === me ? 'you' : name(actor));
  const via = viaWords(e.via);
  if (e.field === 'move') {
    if (e.to_kind === 'done') return { icon: '✓', text: `Done${via}` };
    if (e.to_kind === 'closed') return { icon: '✕', text: `Closed${via}` };
    if ((e.from_kind === 'done' || e.from_kind === 'closed') && e.to_kind === 'work') return { icon: '↺', text: `Reopened by ${by(e.actor)}${via}` };
    if (e.owner && e.was_owner && e.owner !== e.was_owner) return { icon: '⇄', who: `${name(e.was_owner)} → ${name(e.owner)}`, text: via.slice(3) };
    return null;
  }
  if (e.field === 'reassign' && e.old && e.new && e.old !== e.new) return { icon: '⇄', who: `${name(e.old)} → ${name(e.new)}`, text: via.slice(3) };
  if (e.field === 'answer' && (e.new === 'ok' || e.new === 'no')) {
    const who = e.actor && e.actor === me ? 'You' : name(e.actor);
    return { icon: '✓', who: `${who}:`, text: `${e.new === 'ok' ? 'Approved' : 'Changes asked'}${via}`, said: true };
  }
  return null;
}

/** The kinds of stored activity an R4 bundle holds, each with what one of it is called. */
const ACTIVITY: Record<string, string> = { file: 'files', document: 'files', link: 'links', subtask: 'sub-tasks', merge_queue_failed: 'merge failures' };

/** One piece of activity as a bundle's line: a file or a page by its shown name, a link by its title, a sub-task by its
    title where the reader may open it, a merge-queue failure with its reason. Null for a removal (silent). */
export function activityItem(e: StreamEvent, t: Pick<TaskData, 'children'>): { text: string; href?: string } | null {
  const added = e.new ?? '';
  if (!added) return null;
  if (e.field === 'file' || e.field === 'document') return { text: tabLabel(added) };
  if (e.field === 'link') return { text: e.note && e.note !== 'removed' ? e.note : added, href: added };
  if (e.field === 'subtask') {
    const child = t.children.find((c) => c.id === added);
    return child ? { text: child.title, href: `/task/${child.id}` } : { text: 'A sub-task' };
  }
  if (e.field === 'merge_queue_failed') {
    const url = added.split('@')[0] ?? '';
    return { text: e.note ? `Merge queue failed: ${e.note}` : 'Merge queue failed', ...(/^https?:\/\//.test(url) && { href: url }) };
  }
  return null;
}

/** "6 files & links": how many, and of what. */
function bundleWords(kinds: string[]): string {
  const names = [...new Set(kinds.map((k) => ACTIVITY[k]!))];
  const what = names.length === 1 ? names[0]! : `${names.slice(0, -1).join(', ')} & ${names.at(-1)}`;
  return `${kinds.length} ${what}`;
}

/** The task's history as Comments draws it, oldest first: R3 lines, and the stored activity of one actor with no
    message or line between folded into one R4 bundle (two or more), else drawn as its own line. `times`: the
    loaded messages' times, which end a run of activity. */
export function streamLines(t: Pick<TaskData, 'children'>, events: readonly StreamEvent[], times: readonly number[], name: NameOf, me: string | undefined): StreamLine[] {
  const rows = events
    .map((e, i) => ({ e, i, at: timeOf(e.created_at) }))
    .filter((x): x is { e: StreamEvent; i: number; at: number } => x.at !== null)
    .sort((a, b) => a.at - b.at || a.i - b.i);
  const said = [...times].sort((a, b) => a - b);
  const out: StreamLine[] = [];
  let run: { e: StreamEvent; at: number; item: { text: string; href?: string } }[] = [];
  const end = () => {
    if (!run.length) return;
    const first = run[0]!;
    const key = first.e.id ?? `${first.e.field}:${first.at}`;
    const at = run.at(-1)!.e.created_at!;
    if (run.length === 1) {
      const lone = first.e.field === 'merge_queue_failed';
      out.push({ key, at, icon: lone ? '✕' : '▸', ...(!lone && { who: name(first.e.actor) }), text: first.item.text, ...(first.item.href && { href: first.item.href }) });
    } else {
      out.push({ key, at, icon: '▸', who: name(first.e.actor), text: bundleWords(run.map((r) => r.e.field ?? '')), items: run.map((r, n) => ({ key: r.e.id ?? String(n), ...r.item })) });
    }
    run = [];
  };
  // whether a message was said between two times: it ends a run
  const between = (a: number, b: number) => said.some((s) => s > a && s <= b);
  for (const { e, at } of rows) {
    const field = e.field ?? '';
    if (Object.hasOwn(ACTIVITY, field)) {
      const item = activityItem(e, t);
      if (!item) continue;
      const last = run.at(-1);
      if (last && (last.e.actor !== e.actor || between(last.at, at))) end();
      run.push({ e, at, item });
      continue;
    }
    const line = eventLine(e, name, me);
    if (!line) continue;
    end();
    out.push({ key: e.id ?? `${field}:${at}`, at: e.created_at!, ...line });
  }
  end();
  return out;
}

/** A question as two asks compare it: its words, case and spacing aside. */
export const sameQuestion = (line: string | null | undefined) => questionLine(line).toLowerCase().split(/\s+/).filter(Boolean).join(' ');

/** The keys of the asks to fold as "Asked again below": of two or more open with the same question, all but the newest. */
export function askedAgain(asks: readonly { key: string; line?: string | null; at?: string | null }[]): Set<string> {
  const newest = new Map<string, { key: string; at: number }>();
  for (const a of asks) {
    const q = sameQuestion(a.line);
    if (!q) continue;
    const at = timeOf(a.at) ?? 0;
    const was = newest.get(q);
    if (!was || at >= was.at) newest.set(q, { key: a.key, at });
  }
  return new Set(asks.filter((a) => sameQuestion(a.line) && newest.get(sameQuestion(a.line))?.key !== a.key).map((a) => a.key));
}

/** The loaded message that asks the ❓ `qmark:<id>`, by its mirror (refs.question), while it is open. */
export function askingMessage(rows: readonly ChatMessage[], requirement: string): ChatMessage | undefined {
  const id = requirement.startsWith('qmark:') ? requirement.slice('qmark:'.length) : null;
  if (!id) return undefined;
  return rows.find((m) => !m.deleted && !m.hidden && (m.refs?.question as { id?: string } | undefined)?.id === id);
}
