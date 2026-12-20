import { useQuery } from '@tanstack/react-query';
import { useEffect, useLayoutEffect, useRef, useState, type FocusEvent, type RefObject } from 'react';
import { jumpTo } from '@/conversation';
import { taskRefOf } from '@/conversation/links';
import { HeadList, useStaleMs, type HeadRow } from '@/conversation/HeadList';
import { headOrder, marksFor, moreText } from '@/conversation/headMarks';
import { useOpenTasks } from '@/conversation/StatusDots';
import { questionLine } from '@/features/task/exports';
import { flowQuery, forYouRows, type Flow } from '@/features/tasks/routing';
import { useFollow } from '@/live';
import { laser, motionLevel, play } from '@/motion';
import { dot } from './dot';
import { limitHref, ticoFeedQuery } from './feed';
import { showChat } from './threads/queries';
import { followed, trackDots, trackRows, type TrackDot, type TrackRow } from './tracker';
import './askStrip.css';

/* Tico's head (paradigms P12), its tracker, as "Tidy dots" (conversation/headMarks.ts): what waits on the person, an
   amber dot each, first, from Needs you's read (GET /api/v2/needs-you) in its order; then the open tasks they asked for
   that someone else is on, a hollow ring each. At most HEAD_MARKS (fewer when the head is narrow), then a quiet "+N"
   for the rest ("99+" past 99), as one button at least 44 px tall that drops the list over the chat (HeadList). A dot
   that comes while the strip shows pops in, and a new task's dot takes a laser from the message that links it in
   Tico's chat (else from Tico's Dot); a dot that goes shrinks out. An ask's row says what is needed, a followed task's
   its title; tapping one opens the task, the Inbox (an ask with no task: it is answered there), the message a Confirm
   card waits at, or the limit that holds an agent. Nothing waiting or followed: no strip. */

/** Pressing an ask's row: beside its address, if any, a Confirm card waiting at a message jumps to that message; one in
    Tico's own chat shows that thread first (Main, while another is open). */
function openAsk(l: AskLine): void {
  if (!l.jump) return;
  // the jump waits for its chat to be drawn (Outline.tsx jumpTo), however soon the thread shows
  void showChat(l.jump.chat);
  jumpTo(l.jump.chat, l.jump.message);
}
/** What the strip's follow keeps current (live/follow.ts): the person's task lists, and Tico's feed. */
const FED = [['tasks', 'list'], ticoFeedQuery.queryKey];

/** One row of the list: its ask line, who asks, since when, and where it opens: an address, and the message it waits
    at in a chat (`jump`), or both. */
export interface AskLine {
  key: string;
  /** The task it is on, when it is on one. */
  task?: string;
  /** The Needs you row it is, when the person may snooze it for themselves (`snoozable`), at the version drawn. */
  snooze?: HeadRow['snooze'];
  line: string;
  who: string | null;
  since: string;
  href: string | null;
  jump?: { chat: string; message: string };
}

/** Needs you's items, then the Confirm cards and holds with no task, all in the server's order (`itemIds`). `room` is
    Tico's own chat: an item waiting there jumps to its message in place, with no address to go to. */
export function askLines(flow: Flow, room?: string | null): AskLine[] {
  // each item its own line, a task's second ask too; an ask with no task is answered in the Inbox, its card among the rest
  const lines = forYouRows(flow).flatMap((row): AskLine[] => {
    if (row.request) {
      const r = row.request;
      const snoozable = (r as { snoozable?: boolean }).snoozable === true;
      const snooze = snoozable ? { id: r.id, ...(r.item_version && { version: r.item_version }) } : undefined;
      return [{ key: row.key, line: r.line || r.about || 'An ask', who: r.from_id ?? null, since: r.since ?? '', href: '/inbox', ...(snooze && { snooze }) }];
    }
    const t = row.task;
    const href = `/task/${t.number ?? encodeURIComponent(t.id)}`;
    return row.entries.map((e) => ({
      key: e.id,
      task: t.id,
      line: questionLine(e.line) || t.title,
      who: t.owner_id,
      since: t.since,
      href,
      ...(e.snoozable && { snooze: { id: e.id, ...(e.version && { version: e.version }), gone: { task: t.id, wait: e.wait } } }),
    }));
  });
  for (const it of flow.taskless ?? []) {
    const base = { key: it.id, line: questionLine(it.line) || 'An ask', who: it.from_id ?? null, since: it.since ?? '' };
    if (it.kind === 'notice') {
      const bot = it.notice?.bot;
      lines.push({ ...base, href: bot ? limitHref(bot, it.notice?.period) : null });
      continue;
    }
    // a Confirm card waits at its message: in Tico's chat, a jump in place; elsewhere its chat, then the jump
    const chat = it.conversation_id ?? null;
    const message = it.message_id ?? null;
    const jump = chat && message ? { chat, message } : undefined;
    lines.push({ ...base, href: chat && chat !== room ? `/threads/${encodeURIComponent(chat)}` : null, ...(jump && { jump }) });
  }
  const at = new Map((flow.itemIds ?? []).map((id, i) => [id, i]));
  const place = (l: AskLine) => at.get(l.key) ?? Number.MAX_SAFE_INTEGER;
  return lines
    .map((l, i) => ({ l, i }))
    .sort((a, b) => place(a.l) - place(b.l) || a.i - b.i)
    .map(({ l }) => l);
}

/** A dot's pop as it comes, and a dot's shrink as it goes (Emil's rules: ease-out, scale from .95, under 300ms). */
const EASE_OUT = 'cubic-bezier(.23,1,.32,1)';
export const POP_MS = 250;
export const LEAVE_MS = 220;
/** The list's rows moving into their new places. */
export const FLIP_MS = 260;

/** `items` and, for LEAVE_MS after each goes, the ones that went, in the places they had, marked `leaving` (at motion
    Off they only fade: askStrip.css). */
export function useLeaving<T extends { key: string }>(items: readonly T[]): (T & { leaving?: boolean })[] {
  const sig = items.map((i) => i.key).join('\n');
  const [was, setWas] = useState<{ sig: string; items: readonly T[] }>({ sig, items });
  const [gone, setGone] = useState<{ item: T; at: number }[]>([]);
  if (was.sig !== sig) {
    const now = new Set(items.map((i) => i.key));
    const left = was.items.map((item, at) => ({ item, at })).filter((x) => !now.has(x.item.key));
    setWas({ sig, items });
    setGone((g) => [...g.filter((x) => !now.has(x.item.key) && !left.some((l) => l.item.key === x.item.key)), ...left]);
  }
  useEffect(() => {
    if (!gone.length) return;
    const t = setTimeout(() => setGone([]), LEAVE_MS);
    return () => clearTimeout(t);
  }, [gone]);
  const out: (T & { leaving?: boolean })[] = [...items];
  for (const g of [...gone].sort((a, b) => a.at - b.at)) out.splice(Math.min(g.at, out.length), 0, { ...g.item, leaving: true });
  return out;
}

/** The first `n` dots that stay, and the ones leaving among them that were in sight (the last one too, as the strip
    empties): a dot "+N" held never mounts to shrink out. */
export function shownOf<T extends { leaving?: boolean }>(dots: readonly T[], n: number): T[] {
  const out: T[] = [];
  let kept = 0;
  for (const d of dots) {
    if (kept >= Math.max(n, 1)) break;
    if (!d.leaving) {
      if (kept >= n) break;
      kept++;
    }
    out.push(d);
  }
  return out;
}

/** Where a task's laser leaves from: the newest link to it (by its id or its number) in Tico's chat that shows, else
    Tico's Dot in the head. */
function sourceOf(box: Element, refs: readonly string[]): Element | null {
  const head = box.closest('header');
  const sheet = head?.parentElement;
  if (head && sheet && refs.length) {
    const pane = sheet.getBoundingClientRect();
    const links = [...sheet.querySelectorAll<HTMLAnchorElement>('a[href]')].filter((a) => {
      if (head.contains(a)) return false;
      const ref = taskRefOf(a.getAttribute('href') ?? '', location.origin);
      return !!ref && refs.includes(ref);
    });
    for (const a of links.reverse()) {
      const r = a.getBoundingClientRect();
      if (r.height && r.bottom > pane.top && r.top < pane.bottom) return a.closest('[data-target^="message:"]') ?? a;
    }
  }
  return head?.querySelector('.dw') ?? null;
}

/** Each dot that comes once the strip has drawn pops in; a new task's (made after that) takes a laser first. The dots
    drawn before both reads are in never pop: the strip is only arriving. When one goes, the dots after it glide into
    its spot (transform only). */
function useArrivals(box: RefObject<HTMLSpanElement | null>, settled: boolean, sig: string) {
  const seen = useRef(new Set<string>());
  const since = useRef<number | null>(null);
  const lefts = useRef(new Map<string, number>());
  useLayoutEffect(() => {
    const root = box.current;
    if (!root) return;
    const dots = [...root.querySelectorAll<HTMLElement>('.as [data-key]')];
    const base = since.current;
    if (settled && base === null) since.current = Date.now();
    const was = lefts.current;
    lefts.current = new Map(dots.map((d) => [d.dataset.key ?? '', d.offsetLeft]));
    for (const dot of dots) {
      const key = dot.dataset.key ?? '';
      const before = was.get(key);
      const left = dot.offsetLeft;
      if (before !== undefined && before !== left && !dot.dataset.leaving && motionLevel() !== 'off')
        play(dot, [{ transform: `translateX(${before - left}px)` }, { transform: 'none' }], { duration: LEAVE_MS, easing: EASE_OUT });
      if (seen.current.has(key)) continue;
      seen.current.add(key);
      if (!settled || base === null || dot.dataset.leaving) continue;
      const off = motionLevel() === 'off';
      const pop = () =>
        play(dot, off ? [{ opacity: 0 }, { opacity: 1 }] : [{ transform: 'scale(.95)', opacity: 0 }, { transform: 'none', opacity: 1 }], {
          duration: off ? 120 : POP_MS,
          easing: EASE_OUT,
        });
      const made = Date.parse(dot.dataset.made ?? '');
      const refs = [dot.dataset.task, dot.dataset.num].filter((r): r is string => !!r);
      const from = dot.dataset.kind === 'on' && made > base ? sourceOf(root, refs) : null;
      if (!from) {
        pop();
        continue;
      }
      dot.style.opacity = '0';
      laser(from, dot, {
        onHit: () => {
          dot.style.opacity = '';
          pop();
        },
      });
    }
  }, [box, settled, sig]);
}

/** The list's rows glide to their new places when it changes while open (FLIP, transform only); none on opening. */
function useFlip(list: RefObject<HTMLUListElement | null>, order: string) {
  const at = useRef(new Map<string, number>());
  useLayoutEffect(() => {
    const ul = list.current;
    if (!ul) {
      at.current = new Map();
      return;
    }
    const was = at.current;
    const next = new Map<string, number>();
    for (const li of ul.querySelectorAll<HTMLElement>(':scope > li[data-key]')) {
      const key = li.dataset.key ?? '';
      const top = li.offsetTop;
      next.set(key, top);
      const before = was.get(key);
      if (before === undefined || before === top || motionLevel() === 'off') continue;
      play(li, [{ transform: `translateY(${before - top}px)` }, { transform: 'none' }], { duration: FLIP_MS, easing: EASE_OUT });
    }
    at.current = next;
  }, [list, order]);
}

/** A tracker row as the list draws it: asks wait on the person; a followed task is work. */
const headRowOf = (r: TrackRow): HeadRow => ({
  key: r.key,
  kind: r.kind === 'ask' ? 'wait' : 'work',
  line: r.line,
  who: r.worker,
  at: r.at,
  href: r.href,
  ...(r.running && { running: true }),
  ...(r.task && { task: r.task }),
  ...(r.ask?.snooze && { snooze: r.ask.snooze }),
});

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The strip for `me`, the signed-in person, in Tico's chat `room`. */
export function AskStrip({ me, room }: { me: string; room?: string | null }) {
  // the tasks the person asked for: a task finishing, or one of theirs moving, reaches Tico's lines (tico/feed.ts) and
  // the tracker's rings. The strip shows only while Tico's sheet is open: once it folds, the feed is no longer kept
  // current, so it reads again when the sheet opens.
  useFollow({ party: me }, FED);
  const flow = useQuery(flowQuery);
  const lines = flow.data ? askLines(flow.data, room) : [];
  const waiting = !!room && lines.some((line) => line.jump?.chat === room);
  useEffect(() => {
    if (waiting) return dot.set('wait');
  }, [waiting]);
  const { rows: held, reads } = useOpenTasks(me);
  const heldFailed = reads.some((r) => r.isError && r.data === undefined);
  const on = held ? followed(held, lines, me) : [];
  const tracked = trackRows(lines, on);
  const byKey = new Map(tracked.map((r) => [r.key, r]));
  const nums = new Map(on.map((t) => [t.id, t.number != null ? String(t.number) : undefined]));
  // both reads in (or the tasks' failed): only then is a dot that comes new
  const settled = !!flow.data && (!!held || heldFailed);
  const [picked, setOpen] = useState(false);
  // what the rows' ages count from: when the list opens
  const [now, setNow] = useState(() => Date.now());
  // what waits on the person first, a hairline, then the work, newest first, stale work last
  const rows = headOrder(tracked.map(headRowOf), now, useStaleMs());
  // the marks in the list's order: needs-you fills them first
  const dots = new Map(trackDots(lines, on).map((d) => [d.key, d]));
  const all = rows.flatMap((r) => dots.get(r.key) ?? []);
  // open only while it has rows: emptied while open, it shuts and stays shut when one comes
  const open = picked && rows.length > 0;
  if (picked && !rows.length) setOpen(false);
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);

  // The head's free width, so the dots never run under its controls: read when drawn and as it changes.
  const [width, setWidth] = useState<number | null>(null);
  const shown = marksFor(all.length, width);
  const present = useLeaving<TrackDot>(all);
  const drawn = shownOf(present, shown);
  // nothing draws until both reads are in: a strip that grows a moment later says the wrong thing first
  const some = settled && drawn.length > 0;
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    // 0: not laid out (yet): every dot, as before it is measured
    const read = () => setWidth(el.clientWidth || null);
    read();
    if (typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => ro.disconnect();
  }, [some]);
  useArrivals(box, settled, drawn.map((d) => d.key).join('\n'));
  useFlip(list, open ? rows.map((r) => r.key).join('\n') : '');

  // A tap anywhere off the strip and its list closes it (focus may stay on the page under it), and so does Escape,
  // which goes no further (a phone's card would tuck on it) and puts focus back on the strip.
  useLayoutEffect(() => {
    if (!open) return;
    const off = (e: PointerEvent) => {
      if (!(e.target instanceof Node) || !box.current?.contains(e.target)) setOpen(false);
    };
    const esc = (e: globalThis.KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
      button.current?.focus();
    };
    document.addEventListener('pointerdown', off, true);
    document.addEventListener('keydown', esc, true);
    return () => {
      document.removeEventListener('pointerdown', off, true);
      document.removeEventListener('keydown', esc, true);
    };
  }, [open]);
  // Focus moving to something off the strip and its list closes it. Focus going nowhere (a press on the list's own
  // edge or scrollbar, or a browser that gives a pressed button no focus) does not: the press above decides that.
  const onBlur = (e: FocusEvent<HTMLSpanElement>) => {
    if (open && e.relatedTarget instanceof Node && !box.current?.contains(e.relatedTarget)) setOpen(false);
  };

  if (!some) return <span className="as-box" ref={box} />;
  const more = all.length - shown;
  const asks = lines.length;
  const label = [asks && `${count(asks, 'thing waits', 'things wait')} on you`, on.length && count(on.length, 'task you follow', 'tasks you follow')].filter(Boolean).join(', ');
  const go = (r: HeadRow) => {
    setOpen(false);
    const ask = byKey.get(r.key)?.ask;
    if (ask) openAsk(ask);
  };
  return (
    <span className="as-box" ref={box} onBlur={onBlur}>
      <button
        ref={button}
        type="button"
        className="as"
        aria-expanded={open}
        aria-label={label || undefined}
        // only its last dots leaving: nothing to open
        disabled={!all.length}
        onClick={() => {
          if (!open) setNow(Date.now());
          setOpen(!open);
        }}
      >
        {drawn.map((d) => (
          <i
            key={d.key}
            data-key={d.key}
            data-kind={d.kind}
            data-made={d.made}
            data-task={d.task}
            data-num={d.task && nums.get(d.task)}
            data-leaving={d.leaving || undefined}
            className={[d.kind === 'ask' ? 'as-dot' : 'as-on', d.leaving && 'is-leaving'].filter(Boolean).join(' ')}
          />
        ))}
        {more > 0 && <span className="as-more">{moreText(more)}</span>}
      </button>
      {open && <HeadList rows={rows} now={now} onGo={go} listRef={list} />}
    </span>
  );
}
