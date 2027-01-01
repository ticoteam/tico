import { useQuery } from '@tanstack/react-query';
import type { Task } from '@/api/schema';
import { meQuery } from '@/data';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { fmtWhen } from '@/lib';
import { newAddressFor } from '@/oldAddress/map';
import './status.css';
import { useNeedsYouRead } from '@/features/tasks/routing';

/* A task's one status line (the server's `status_line`, task_reads.status_line), the same in its head and over its
   chat's message box (a board card shows it as a mark, tasks/TasksPage.tsx Card); the stream sends it again as it changes. What it is about is the task's turn: whose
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

/** The line. */
export function StatusLine({ t, me, waits }: { t: Shown; me: string | undefined; waits?: boolean }) {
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
          <Link className="status-fix" href={href}>
            Fix
          </Link>
        </>
      )}
    </span>
  );
}

/** The line for the signed-in person: Needs you (the Dot) as Needs you names the task, from what is already read; no
    Dot, never the turn's, until it is. */
export function TaskStatus({ t }: { t: Shown & { id: string } }) {
  const me = useQuery(meQuery).data?.id;
  const needs = useNeedsYouRead();
  // A task detail can name a missing connection without changing the agent's turn or the board.
  const href = t.turn?.href;
  if (t.status_line === 'up_next' && !needs?.has(t.id) && (href === '#/settings/providers' || href === '#/library/tools')) {
    return (
      <span className="status-line">
        <Link className="status-fix" href={href.slice(1)}>{t.turn?.line}</Link>
      </span>
    );
  }
  return <StatusLine t={t} me={me} waits={!!needs?.has(t.id)} />;
}
