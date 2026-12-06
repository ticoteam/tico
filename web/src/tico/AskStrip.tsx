import { useQuery } from '@tanstack/react-query';
import { useEffect, useLayoutEffect, useRef, useState, type FocusEvent, type KeyboardEvent, type RefObject } from 'react';
import { refusal, run } from '@/actions';
import { jumpTo } from '@/conversation';
import { taskRefOf } from '@/conversation/links';
import { useOpenTasks } from '@/conversation/StatusDots';
import { ageOf } from '@/conversation/taskDots';
import { useActor } from '@/data';
import { questionLine } from '@/features/task/exports';
import { flowQuery, forYouItems, forYouRows, loadSwipe, snoozableRow, type Flow, type ForYouRow } from '@/features/tasks/routing';
import { Avatar } from '@/kit/Avatar';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { useFollow } from '@/live';
import { laser, motionLevel, play } from '@/motion';
import { limitHref, ticoFeedQuery } from './feed';
import { showChat } from './threads/queries';
import { byWorker, followed, trackDots, trackRows, type TrackDot, type TrackRow } from './tracker';
import { TrackSwipe, type TrackSide } from './TrackSwipe';
import './askStrip.css';

/* Tico's head (paradigms P12), its tracker: what waits on the person, an amber dot each, first, from For you's read
   (GET /api/v2/needs-you) in its order; then the open tasks they asked for that someone else is on, a green ring each
   (tico-tracker-moments i2, pick 1). Up to MAX_DOTS (fewer when the head is narrow), then "+N", as one button at least
   44 px tall that drops the list over the chat. A dot that comes while the strip shows pops in, and a new task's dot
   takes a laser from the message that links it in Tico's chat (else from Tico's Dot); a dot that goes shrinks out.
   The list sorts by who is on each row, waits-on-you first (pick 2): each row starts with that face, an amber ring
   when it waits on the person, a turning green arc while an agent runs on it. An ask's row says what is needed, a
   followed task's its title; tapping one opens the task, an ask's sheet, the message a question or Confirm card waits
   at, or the limit that holds an agent. A task's row swipes right to Done and an ask the person may snooze left to
   Tomorrow, for them alone (pick 4). Nothing waiting or followed: no strip. */

export const MAX_DOTS = 8;

/** Pressing an ask's row (here, or its face on Tico's bar): beside its address, if any, a question waiting at a message
    jumps to that message; one in Tico's own chat shows that thread first (Main, while another is open). */
export function openAsk(l: AskLine): void {
  if (!l.jump) return;
  // the jump waits for its chat to be drawn (Outline.tsx jumpTo), however soon the thread shows
  void showChat(l.jump.chat);
  jumpTo(l.jump.chat, l.jump.message);
}
/** What the strip's follow keeps current (live/follow.ts): the person's task lists, and Tico's feed. */
const FED = [['tasks', 'list'], ticoFeedQuery.queryKey];
/** A dot and the gap after it, the button's side padding, and the room "+N" takes: the strip's own measures. */
const DOT_PX = 8;
const GAP_PX = 4;
const PAD_PX = 16;
const MORE_PX = 32;

/** One row of the list: its ask line, who asks, since when, and where it opens: an address, and the message it waits
    at in a chat (`jump`), or both. */
export interface AskLine {
  key: string;
  /** The task it is on, when it is on one. */
  task?: string;
  line: string;
  /** The task's title, or what an ask with no task is about: what Tico's bar names it by (YourTurn.tsx). */
  title?: string;
  who: string | null;
  since: string;
  href: string | null;
  jump?: { chat: string; message: string };
  /** For you's row it is (none for a ❓, Confirm card or hold with no task): what Tomorrow snoozes. */
  row?: ForYouRow;
}

/** For you's rows, then the ❓s, Confirm cards and holds with no task, all in the server's order (`itemIds`). `room` is
    Tico's own chat: an item waiting there jumps to its message in place, with no address to go to. */
export function askLines(flow: Flow, room?: string | null): AskLine[] {
  // each item its own line, a task's too: Tomorrow snoozes that item alone
  const lines: AskLine[] = forYouItems(forYouRows(flow)).map((row): AskLine => {
    if (row.request) {
      const it = row.request;
      // an ask with no task opens its sheet over For you (`?ask=`, features/tasks/AskSheet.tsx)
      return { key: row.key, line: it.line || it.about || 'An ask', ...(it.about ? { title: it.about } : {}), who: it.from_id ?? null, since: it.since ?? '', href: `/tasks?ask=${encodeURIComponent(it.id)}`, row };
    }
    const t = row.task;
    return { key: row.key, task: t.id, line: questionLine(row.entry.line) || t.title, title: t.title, who: t.owner_id, since: t.since, href: `/task/${t.number ?? encodeURIComponent(t.id)}`, row };
  });
  for (const it of flow.taskless ?? []) {
    const base = { key: it.id, line: questionLine(it.line) || 'An ask', who: it.from_id ?? null, since: it.since ?? '' };
    if (it.kind === 'notice') {
      const bot = it.notice?.bot;
      lines.push({ ...base, href: bot ? limitHref(bot, it.notice?.period) : null });
      continue;
    }
    // a ❓ or a Confirm card waits at its message: in Tico's chat, a jump in place; elsewhere its chat, then the jump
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

/** How many dots fit `width` (null: not measured yet) beside the "+N" that `n` needs, at least one, at most MAX_DOTS. */
export function dotsFor(n: number, width: number | null): number {
  const most = Math.min(n, MAX_DOTS);
  if (width === null) return most;
  const room = (w: number) => Math.floor((w - PAD_PX + GAP_PX) / (DOT_PX + GAP_PX));
  if (n <= MAX_DOTS && room(width) >= n) return n;
  return Math.max(1, Math.min(most, room(width - MORE_PX)));
}

/** What a screen reader hears of a row's face: who is on it, and its ring. */
const RING_WORDS = { wait: 'waits on you', work: 'working now' } as const;

/** The row's face: whoever is on it, with an amber ring when it waits on the person, a turning green arc while an
    agent runs on it; a person's has none. Read aloud as the row's first words. */
function Face({ id, ring }: { id: string | null; ring: 'wait' | 'work' | null }) {
  const who = useActor(id ?? undefined);
  const said = ring ? RING_WORDS[ring] : null;
  if (!id) return <span className="as-face">{said && <span className="sr-only">{said}</span>}</span>;
  const kind = who?.kind ?? (id.startsWith('bot:') ? 'agent' : 'person');
  const name = who?.name ?? (kind === 'agent' ? 'Agent' : 'Person');
  return (
    <span className={ring ? `as-face is-${ring}` : 'as-face'}>
      <Avatar decorative kind={kind} name={name} hue={who?.hue} size={22} live={ring === 'work' && kind === 'agent'} />
      <span className="sr-only">{said ? `${name}, ${said}` : name}</span>
    </span>
  );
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

/** The list's rows glide to their new places when it changes while open (FLIP, transform only); none on opening, and
    none for the change a button (a key) made: `stillRef` holds until the order next changes. */
function useFlip(list: RefObject<HTMLUListElement | null>, order: string, stillRef: RefObject<boolean>) {
  const at = useRef(new Map<string, number>());
  useLayoutEffect(() => {
    const ul = list.current;
    if (!ul) {
      at.current = new Map();
      return;
    }
    const was = at.current;
    const quiet = stillRef.current;
    stillRef.current = false;
    const next = new Map<string, number>();
    for (const li of ul.querySelectorAll<HTMLElement>(':scope > li[data-key]')) {
      const key = li.dataset.key ?? '';
      const top = li.offsetTop;
      next.set(key, top);
      const before = was.get(key);
      if (before === undefined || before === top || quiet || motionLevel() === 'off') continue;
      play(li, [{ transform: `translateY(${before - top}px)` }, { transform: 'none' }], { duration: FLIP_MS, easing: EASE_OUT });
    }
    at.current = next;
  }, [list, order, stillRef]);
}

/** A task change from the list, through the task actions (task.done): true once saved; a refusal says why. */
const act = (id: 'task.done', input: Record<string, unknown>) => async (): Promise<boolean> => {
  const r = await run(id, input, { via: 'click' });
  if (!r.ok && !r.told) toast(refusal(r, 'Not saved', 'You can’t do that on this task'));
  return r.ok;
};

/** Tomorrow: For you's own Snooze (features/tasks/swipe.tsx snoozeSide), for the person alone until 8:00; the task, its
    stage and whoever is on it do not change. It says a refusal, and has its Undo bar. */
const snooze = (row: ForYouRow) => async (): Promise<boolean> => {
  const { snoozeSide } = await loadSwipe();
  return (await snoozeSide(row)?.run()) === true;
};

/** A row's sides: right is Done where it is on a task; left Tomorrow on any ask the person may snooze (`snoozable`). */
function sidesOf(r: TrackRow): { right?: TrackSide; left?: TrackSide } {
  const row = r.ask?.row;
  return {
    ...(r.task && { right: { label: 'Done', name: 'Done', icon: 'check', run: act('task.done', { task: r.task }) } satisfies TrackSide }),
    ...(row && snoozableRow(row) && { left: { label: 'Tomorrow', name: 'Snooze until tomorrow', icon: 'moon', run: snooze(row) } satisfies TrackSide }),
  };
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The strip for `me`, the signed-in person, in Tico's chat `room`. */
export function AskStrip({ me, room }: { me: string; room?: string | null }) {
  // the tasks the person asked for: a task finishing, or one of theirs moving, reaches Tico's lines (tico/feed.ts) and
  // the tracker's green dots. The strip shows only while Tico's sheet is open: once it folds, the feed is no longer kept
  // current, so it reads again when the sheet opens.
  useFollow({ party: me }, FED);
  const flow = useQuery(flowQuery);
  const asked = flow.data ? askLines(flow.data, room) : [];
  const { rows: held, reads } = useOpenTasks(me);
  const heldFailed = reads.some((r) => r.isError && r.data === undefined);
  const following = held ? followed(held, asked, me) : [];
  // Rows a swipe or a button saved go at once: a snooze patches no list, and an ask's Done leaves Needs-you as it was
  // until its next read. Each stays hidden until the data drops it, or Needs-you reads afresh (then the data says).
  const [hidden, setHidden] = useState<ReadonlyMap<string, number>>(() => new Map());
  const stampRef = useRef(flow.dataUpdatedAt);
  useLayoutEffect(() => {
    stampRef.current = flow.dataUpdatedAt;
  });
  if (hidden.size) {
    const here = new Set([...asked.map((l) => l.key), ...following.map((t) => `t:${t.id}`)]);
    const keep = [...hidden].filter(([k, at]) => here.has(k) && at === flow.dataUpdatedAt);
    if (keep.length !== hidden.size) setHidden(new Map(keep));
  }
  const hide = (key: string) => {
    const at = stampRef.current;
    setHidden((h) => new Map(h).set(key, at));
  };
  const lines = asked.filter((l) => !hidden.has(l.key));
  const on = following.filter((t) => !hidden.has(`t:${t.id}`));
  const all = trackDots(lines, on);
  const rows = byWorker(trackRows(lines, on));
  const nums = new Map(on.map((t) => [t.id, t.number != null ? String(t.number) : undefined]));
  // both reads in (or the tasks' failed): only then is a dot that comes new
  const settled = !!flow.data && (!!held || heldFailed);
  const [picked, setOpen] = useState(false);
  // what the rows' ages count from: when the list opens
  const [now, setNow] = useState(() => Date.now());
  // open only while it has rows: emptied while open, it shuts and stays shut when one comes
  const open = picked && rows.length > 0;
  if (picked && !rows.length) setOpen(false);
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);

  // The head's free width, so the dots never run under its controls: read when drawn and as it changes.
  const [width, setWidth] = useState<number | null>(null);
  const shown = dotsFor(all.length, width);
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
  // a change a button made moves nothing in the list
  const stillRef = useRef(false);
  useFlip(list, open ? rows.map((r) => r.key).join('\n') : '', stillRef);

  // a tap anywhere off the strip and its list closes it (focus may stay on the page under it)
  useLayoutEffect(() => {
    if (!open) return;
    const off = (e: PointerEvent) => {
      if (!(e.target instanceof Node) || !box.current?.contains(e.target)) setOpen(false);
    };
    document.addEventListener('pointerdown', off, true);
    return () => document.removeEventListener('pointerdown', off, true);
  }, [open]);
  // focus leaving the strip and its list closes it
  const onBlur = (e: FocusEvent<HTMLSpanElement>) => {
    if (open && !(e.relatedTarget instanceof Node && box.current?.contains(e.relatedTarget))) setOpen(false);
  };
  // Escape closes this list only, goes no further (a phone's card would tuck on it), and puts focus back on the strip
  const onKeyDown = (e: KeyboardEvent<HTMLSpanElement>) => {
    if (e.key !== 'Escape' || !open) return;
    e.preventDefault();
    e.stopPropagation();
    setOpen(false);
    button.current?.focus();
  };

  if (!some) return <span className="as-box" ref={box} />;
  const more = all.length - shown;
  const asks = lines.length;
  const label = [asks && `${count(asks, 'thing waits', 'things wait')} on you`, on.length && count(on.length, 'task you follow', 'tasks you follow')].filter(Boolean).join(', ');
  const go = (r: TrackRow) => {
    setOpen(false);
    if (r.ask) openAsk(r.ask);
  };
  return (
    <span className="as-box" ref={box} onBlur={onBlur} onKeyDown={onKeyDown}>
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
        {more > 0 && <span className="as-more">+{more}</span>}
      </button>
      {open && (
        <ul className="as-drop" ref={list}>
          {rows.map((r) => {
            const row = (
              <>
                <Face id={r.worker} ring={r.kind === 'ask' ? 'wait' : r.running ? 'work' : null} />
                <span className="as-line">{r.line}</span>
                <span className="as-age">{ageOf(r.at, now)}</span>
              </>
            );
            const link = r.href ? (
              <Link className="as-row" href={r.href} onClick={() => go(r)}>
                {row}
              </Link>
            ) : (
              <button type="button" className="as-row" onClick={() => go(r)}>
                {row}
              </button>
            );
            const { right, left } = sidesOf(r);
            return (
              <li key={r.key} data-key={r.key}>
                {right || left ? (
                  <TrackSwipe
                    right={right}
                    left={left}
                    onStill={(on) => {
                      stillRef.current = on;
                    }}
                    onDone={() => hide(r.key)}
                  >
                    {link}
                  </TrackSwipe>
                ) : (
                  link
                )}
              </li>
            );
          })}
        </ul>
      )}
    </span>
  );
}
