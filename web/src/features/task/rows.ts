import type { TaskDetailEvent } from '@/api/schema';
import type { ChatMessage, StreamLine, StreamWindow } from '@/conversation';
import type { IconName } from '@/kit/Icon';
import { tabLabel } from './model';
import type { TaskData } from './queries';

/* What a task's Comments draws of its history (task.events) among the messages: R3 event lines (a stage move, done,
   closed, reopened, a handoff, an answer given), each with why under it when the move says (its note and `reasons`),
   and R4 bundles (an agent's files, links, sub-tasks and merge-queue failures between two messages). Snoozes, label and
   field edits stay silent. Only the history inside the loaded messages' time is read (`inWindow`), before anything is
   bundled. */

export type StreamEvent = TaskDetailEvent;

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
const viaOf = (via: string | null | undefined) => (via && Object.hasOwn(VIA, via) ? { via: VIA[via]! } : {});

/** A move's why as one run of sentences: its note (a person's or a bot's own words), then what the server recorded
    (backend/task_engine.py `reasons`: a stage skipped, what was met, what was pushed past). */
function whyOf(e: StreamEvent): { detail?: string } {
  const parts = [e.note, ...(e.reasons ?? [])].map((x) => (x ?? '').trim()).filter(Boolean);
  return parts.length ? { detail: parts.map((x) => (/[.!?…]$/.test(x) ? x : `${x}.`)).join(' ') } : {};
}

const timeOf = (iso: string | null | undefined) => {
  const t = Date.parse(iso ?? '');
  return Number.isNaN(t) ? null : t;
};

/** R3 for one history row, or null when Comments keeps it silent. */
export function eventLine(e: StreamEvent, name: NameOf, me: string | undefined): Omit<StreamLine, 'key' | 'at'> | null {
  const by = (actor: string | null | undefined) => (actor && actor === me ? 'you' : name(actor));
  const via = viaOf(e.via);
  if (e.field === 'move') {
    // A bot did it for the person whose own comment asked (backend/comment_lend.py): say whose word it was. Short, as
    // "via Slack" is: in the task's narrow thread column a longer via cut the name and the verb (QA, 1280 px).
    const lent = e.via === 'comment' ? { via: e.actor && e.actor === me ? 'your comment' : 'comment' } : via;
    const asked = e.via === 'comment' ? { who: by(e.actor), ...lent } : via;
    const why = whyOf(e);
    if (e.to_kind === 'done') return { icon: 'check', text: 'Done', ...asked, ...why };
    if (e.to_kind === 'closed') return { icon: 'close', text: 'Closed', ...asked, ...why };
    if ((e.from_kind === 'done' || e.from_kind === 'closed') && e.to_kind === 'work') return { icon: 'refresh', text: `Reopened by ${by(e.actor)}`, ...via, ...why };
    // One stage to another, by whom ("by Tico" when it moved on by itself): who holds it now is Details' Owner.
    if (e.from_kind === 'work' && e.to_kind === 'work' && e.from_stage && e.to_stage) return { icon: 'arrow', who: e.from_stage, to: e.to_stage, text: `by ${by(e.actor)}`, ...lent, ...why };
    // a move between stages since deleted names only its handoff
    if (e.owner && e.was_owner && e.owner !== e.was_owner) return { icon: 'arrow', who: name(e.was_owner), to: name(e.owner), text: '', ...via };
    return null;
  }
  if (e.field === 'reassign' && e.old && e.new && e.old !== e.new) return { icon: 'arrow', who: name(e.old), to: name(e.new), text: '', ...via };
  if (e.field === 'answer' && (e.new === 'ok' || e.new === 'no')) {
    const who = e.actor && e.actor === me ? 'You' : name(e.actor);
    // A change request is saved on the answer itself, without a separate message in Comments.
    const feedback = e.new === 'no' && e.note?.trim() ? { detail: e.note } : {};
    return { icon: 'check', who: `${who}:`, text: e.new === 'ok' ? 'Approved' : 'Changes asked', said: true, ...feedback, ...via };
  }
  return null;
}

/** The rows inside the loaded messages' time (`windowOf`), none when no message is loaded: a bundle is made only of
    what is inside it. */
export function inWindow(events: readonly StreamEvent[], win: StreamWindow | null): StreamEvent[] {
  if (!win) return [];
  return events.filter((e) => {
    const at = timeOf(e.created_at);
    return at !== null && at >= win.from && at <= win.to;
  });
}

/** The kinds of stored activity an R4 bundle holds, each with what one of it is called. */
const ACTIVITY: Record<string, string> = { file: 'files', document: 'files', link: 'links', subtask: 'sub-tasks', merge_queue_failed: 'merge failures' };
/** A piece of activity on a line of its own: its kind's mark. */
const MARK: Record<string, IconName> = { file: 'file', document: 'file', link: 'link', subtask: 'tasks', merge_queue_failed: 'alert' };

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
      out.push({ key, at, icon: MARK[first.e.field ?? ''] ?? 'chevron', ...(!lone && { who: name(first.e.actor) }), text: first.item.text, ...(first.item.href && { href: first.item.href }) });
    } else {
      out.push({ key, at, icon: 'chevron', who: name(first.e.actor), text: bundleWords(run.map((r) => r.e.field ?? '')), items: run.map((r, n) => ({ key: r.e.id ?? String(n), ...r.item })) });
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

/** The newest loaded comment that asks `me` (`refs.asks`, backend/person_asks.py) and that they have posted nothing
    after: what a comment of theirs answers, as a Reply to it. */
export function askingMe(rows: readonly ChatMessage[], me: string | undefined): ChatMessage | undefined {
  if (!me) return undefined;
  let asking: ChatMessage | undefined;
  for (const m of rows) {
    if (m.deleted || m.hidden) continue;
    if (m.sender_id === me) asking = undefined;
    else if (m.refs?.asks === me) asking = m;
  }
  return asking;
}
