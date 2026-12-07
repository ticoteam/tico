import { useQuery } from '@tanstack/react-query';
import { useLayoutEffect, useRef } from 'react';
import type { Task } from '@/api/schema';
import { meQuery } from '@/data';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { fmtWhen } from '@/lib';
import { newAddressFor } from '@/oldAddress/map';
import './status.css';
import { useNeedsYouRead } from '@/features/tasks/routing';

/* A task's one status line (the server's `status_line`, task_reads.status_line), the same on its board card, its head
   and over its chat's message box; the stream sends it again as it changes. What it is about is the task's turn: whose
   turn Needs you is (said only to that person), and Paused's why and where it is fixed. */

type Line = NonNullable<Task['status_line']>;
/** A line that is said. Queued (`up_next`) says nothing: a task waiting its turn shows no line anywhere. */
type Said = Exclude<Line, 'up_next'>;
type Shown = Pick<Task, 'status_line' | 'turn'>;

const WORDS: Record<Said, string> = {
  starting: 'Starting',
  working: 'Working',
  needs_you: 'Waiting on you',
  paused: 'Paused',
};

/** A limit's hold on its run (task_wakes.RATE_LIMITED, the turn's line): it starts by itself once the window has room. */
const LIMIT_CAUSE = 'paused by a rate limit';
/** Whether Paused is a limit's: said as Paused by a limit, with when it starts again where the turn knows it. */
export const pausedByLimit = (t: Shown): boolean => t.status_line === 'paused' && !!t.turn?.line?.includes(LIMIT_CAUSE);

/** "Paused by a limit, until Today, 3:40 PM", or the line's own word. Past deadlines are omitted. */
export function lineWords(line: Said, t: Shown): string {
  if (line !== 'paused' || !pausedByLimit(t)) return WORDS[line];
  const raw = t.turn?.until;
  const ts = raw ? Date.parse(raw) : NaN;
  const until = Number.isFinite(ts) && ts > Date.now() ? fmtWhen(raw!) : '';
  return until ? `Paused by a limit, until ${until}` : 'Paused by a limit';
}

/** The line this reader sees, or null: none, queued (Up next is never said), or Needs you for someone else. `waits`,
    where the caller knows it (a board card): whether Needs you names the task, which then decides Needs you over the
    turn (Paused keeps its Fix). */
export const lineFor = (t: Shown, me: string | undefined, waits?: boolean): Said | null => {
  const line = t.status_line === 'up_next' ? null : (t.status_line ?? null);
  if (waits !== undefined && line !== 'paused') return waits ? 'needs_you' : line === 'needs_you' ? null : line;
  return line === 'needs_you' && (!me || t.turn?.who !== me) ? null : line;
};

/** Where Paused's Fix goes in this app: the server names the old app's page ("#/settings/computers"). */
export const fixHref = (href: string | null | undefined) => (href ? (href.startsWith('#/') ? newAddressFor(href) : href) : null);

/** The line. `inLink`: it sits inside a link (a board card), which may not hold another: Fix there is only its place,
    and `CardFix` beside the card is the link. */
export function StatusLine({ t, me, inLink = false, waits }: { t: Shown; me: string | undefined; inLink?: boolean; waits?: boolean }) {
  const line = lineFor(t, me, waits);
  if (!line) return null;
  // A limit's hold ends by itself: there is nothing to fix.
  const href = line === 'paused' && !pausedByLimit(t) ? fixHref(t.turn?.href) : null;
  return (
    <span className={`status-line is-${line}`} data-state={line} data-limit={pausedByLimit(t) || undefined} title={line === 'paused' ? t.turn?.line : undefined}>
      {(waits ?? line === 'needs_you') && (
        <span aria-hidden="true">
          <FlowMark size={8} />
        </span>
      )}
      {lineWords(line, t)}
      {href && (
        <>
          {' · '}
          {inLink ? (
            <span className="status-fix status-fix-slot" aria-hidden="true">
              Fix
            </span>
          ) : (
            <Link className="status-fix" href={href}>
              Fix
            </Link>
          )}
        </>
      )}
    </span>
  );
}

/** Paused's Fix on a board card: a real link next to the card's own (so the keyboard reaches it after the card), laid
    over the place the card's line keeps for it. */
export function CardFix({ t, me }: { t: Shown; me: string | undefined }) {
  const ref = useRef<HTMLAnchorElement>(null);
  const href = lineFor(t, me) === 'paused' && !pausedByLimit(t) ? fixHref(t.turn?.href) : null;
  useLayoutEffect(() => {
    const a = ref.current;
    const item = a?.parentElement;
    if (!a || !item) return;
    const place = () => {
      const slot = item.querySelector('.status-fix-slot');
      if (!slot) return;
      // Moved by what is between them now, so a margin or a border on either side does not shift it.
      const s = slot.getBoundingClientRect();
      const now = a.getBoundingClientRect();
      a.style.left = `${a.offsetLeft + s.left - now.left}px`;
      a.style.top = `${a.offsetTop + s.top - now.top}px`;
    };
    place();
    // The line's words move once the web font is in.
    void document.fonts?.ready.then(place);
    if (typeof ResizeObserver === 'undefined') return;
    const watch = new ResizeObserver(place);
    watch.observe(item);
    return () => watch.disconnect();
  }, [href]);
  if (!href) return null;
  return (
    <Link ref={ref} className="status-fix card-fix" href={href} aria-label={`Fix: ${t.turn?.line ?? 'paused'}`}>
      Fix
    </Link>
  );
}

/** The line for the signed-in person: Needs you (the Dot) as Needs you names the task, from what is already read; no
    Dot, never the turn's, until it is. */
export function TaskStatus({ t }: { t: Shown & { id: string } }) {
  const me = useQuery(meQuery).data?.id;
  const needs = useNeedsYouRead();
  return <StatusLine t={t} me={me} waits={!!needs?.has(t.id)} />;
}
