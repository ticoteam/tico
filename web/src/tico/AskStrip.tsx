import { useQuery } from '@tanstack/react-query';
import { useLayoutEffect, useRef, useState, type FocusEvent, type KeyboardEvent } from 'react';
import { jumpTo } from '@/conversation';
import { ageOf } from '@/conversation/taskDots';
import { useActor } from '@/data';
import { questionLine } from '@/features/task/exports';
import { flowQuery, forYouRows, type Flow } from '@/features/tasks/routing';
import { Avatar } from '@/kit/Avatar';
import { Link } from '@/kit/Link';
import { useFollow } from '@/live';
import { limitHref, ticoFeedQuery } from './feed';
import './askStrip.css';

/* Tico's head (paradigms P12): what waits on the person, an amber dot each up to MAX_DOTS (fewer when the head is
   narrow), then "+N", as one button at least 44 px tall that drops the your-turn list over the chat. Only your turn: one
   source, For you's read (GET /api/v2/needs-you), in its order, so the strip, the list and For you never disagree. A row
   says what is needed (the ask line), not the task's title; tapping it opens the task, an ask's sheet, the message a
   question or Confirm card waits at, or the limit that holds a bot. Nothing waiting: no strip. */

export const MAX_DOTS = 8;

/** Pressing an ask's row (here, or its face on Tico's bar): beside its address, if any, a question waiting at a message
    jumps to that message. */
export function openAsk(l: AskLine): void {
  if (l.jump) jumpTo(l.jump.chat, l.jump.message);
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
  line: string;
  /** The task's title, or what an ask with no task is about: what Tico's bar names it by (YourTurn.tsx). */
  title?: string;
  who: string | null;
  since: string;
  href: string | null;
  jump?: { chat: string; message: string };
}

/** For you's rows, then the ❓s, Confirm cards and holds with no task, all in the server's order (`itemIds`). `room` is
    Tico's own chat: an item waiting there jumps to its message in place, with no address to go to. */
export function askLines(flow: Flow, room?: string | null): AskLine[] {
  const lines: AskLine[] = forYouRows(flow).map((row): AskLine => {
    if (row.request) {
      const it = row.request;
      // an ask with no task opens its sheet over For you (`?ask=`, features/tasks/AskSheet.tsx)
      return { key: row.key, line: it.line || it.about || 'An ask', ...(it.about ? { title: it.about } : {}), who: it.from_id ?? null, since: it.since ?? '', href: `/tasks?ask=${encodeURIComponent(it.id)}` };
    }
    const t = row.task;
    return { key: row.key, line: questionLine(row.entry.line) || t.title, title: t.title, who: t.owner_id, since: t.since, href: `/task/${t.number ?? encodeURIComponent(t.id)}` };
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

function Who({ id }: { id: string | null }) {
  const who = useActor(id ?? undefined);
  if (!id) return <span className="as-face" />;
  const name = who?.name ?? (id.startsWith('bot:') ? 'Agent' : 'Person');
  return (
    <span className="as-face">
      <Avatar decorative kind={who?.kind ?? (id.startsWith('bot:') ? 'agent' : 'person')} name={name} hue={who?.hue} size={22} />
    </span>
  );
}

/** The strip for `me`, the signed-in person, in Tico's chat `room`. */
export function AskStrip({ me, room }: { me: string; room?: string | null }) {
  // the tasks the person asked for: a task finishing, or one of theirs moving, reaches Tico's lines (tico/feed.ts). The
  // strip shows only while Tico's sheet is open: once it folds, the feed is no longer kept current, so it reads again
  // when the sheet opens.
  useFollow({ party: me }, FED);
  const flow = useQuery(flowQuery);
  const lines = flow.data ? askLines(flow.data, room) : [];
  const [picked, setOpen] = useState(false);
  // what the rows' ages count from: when the list opens
  const [now, setNow] = useState(() => Date.now());
  // open only while it has rows: emptied while open, it shuts and stays shut when an ask comes
  const open = picked && lines.length > 0;
  if (picked && !lines.length) setOpen(false);
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);

  // The head's free width, so the dots never run under its controls: read when drawn and as it changes.
  const [width, setWidth] = useState<number | null>(null);
  const drawn = lines.length > 0;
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
  }, [drawn]);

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

  if (!lines.length) return <span className="as-box" ref={box} />;
  const shown = dotsFor(lines.length, width);
  const more = lines.length - shown;
  const go = (l: AskLine) => {
    setOpen(false);
    openAsk(l);
  };
  return (
    <span className="as-box" ref={box} onBlur={onBlur} onKeyDown={onKeyDown}>
      <button
        ref={button}
        type="button"
        className="as"
        aria-expanded={open}
        aria-label={`${lines.length} ${lines.length === 1 ? 'thing waits' : 'things wait'} on you`}
        onClick={() => {
          if (!open) setNow(Date.now());
          setOpen(!open);
        }}
      >
        {lines.slice(0, shown).map((l) => (
          <i key={l.key} className="as-dot" />
        ))}
        {more > 0 && <span className="as-more">+{more}</span>}
      </button>
      {open && (
        <ul className="as-drop">
          {lines.map((l) => {
            const row = (
              <>
                <span className="as-line">{l.line}</span>
                <Who id={l.who} />
                <span className="as-age">{ageOf(l.since, now)}</span>
              </>
            );
            return (
              <li key={l.key}>
                {l.href ? (
                  <Link className="as-row" href={l.href} onClick={() => go(l)}>
                    {row}
                  </Link>
                ) : (
                  <button type="button" className="as-row" onClick={() => go(l)}>
                    {row}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </span>
  );
}
