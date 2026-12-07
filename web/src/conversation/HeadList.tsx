import { useQuery } from '@tanstack/react-query';
import type { RefObject } from 'react';
import { refusal, refusalFor, run } from '@/actions';
import { configQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { settleNeedsYou, snoozeForYou } from '@/features/tasks/routing';
import { Avatar } from '@/kit/Avatar';
import { Link } from '@/kit/Link';
import { Swipe, type SwipeSide } from '@/kit/Swipe';
import { toast } from '@/kit/Toast';
import { stripTitleTags } from '@/lib/titleTags';
import { LIST_ROWS, staleMs, tomorrowMorning } from './headMarks';
import { ageOf } from './taskDots';
import './headList.css';

/* The list a head's marks open over the chat (headMarks.ts): a row per live task, its mark, its title, who is on it
   and how long since it changed. What waits on you first, a hairline, then the work, newest first, stale work last and
   dimmed; past LIST_ROWS, a quiet "N more". A row opens its task; Done (a task's) and Snooze (an ask the person may
   snooze, until tomorrow 8:00) are its swipe on a phone and its two buttons on a desktop's hover. */

export interface HeadRow {
  key: string;
  kind: 'wait' | 'work';
  stale?: boolean;
  /** What the row says: an ask's line or the task's title. */
  line: string;
  /** Who is on it: its face. */
  who: string | null;
  /** Its last change. */
  at: string;
  href: string | null;
  /** An agent's turn runs on it now: the face's turning arc. */
  running?: boolean;
  /** Done: the task it is on. */
  task?: string;
  /** Snooze: the Needs you row it is, at the version drawn, and what leaves the list once the server took it. */
  snooze?: { id: string; version?: string; gone?: { task: string; wait: string | null } };
}

/** How long work goes without an update before it is stale: the company's `task_stale_hours`. */
export const useStaleMs = (): number => staleMs(useQuery(configQuery).data?.task_stale_hours);

/** Done through the task actions (task.done); a refusal says why. */
const doneSide = (task: string): SwipeSide => ({
  label: 'Done',
  name: 'Done',
  icon: 'check',
  run: async () => {
    const r = await run('task.done', { task }, { via: 'click' });
    if (!r.ok && !r.told) toast(refusal(r, 'Not saved', 'You can’t do that on this task'));
  },
});

/** Snooze: Needs you's own (PUT /api/v2/inbox/marks), for the person alone until tomorrow 8:00; the task, its stage and
    whoever is on it do not change. */
const snoozeSide = (s: NonNullable<HeadRow['snooze']>): SwipeSide => ({
  label: 'Snooze',
  name: 'Snooze until tomorrow',
  icon: 'clock',
  run: async () => {
    try {
      await snoozeForYou(s.id, tomorrowMorning(), s.version);
    } catch (e) {
      settleNeedsYou();
      toast(refusalFor(e, 'Couldn’t snooze it. Try again.'));
      return;
    }
    settleNeedsYou(s.gone);
  },
});

/** Who is on the row, read aloud after its line; a running agent's face turns. */
function Face({ id, running }: { id: string | null; running?: boolean }) {
  const who = useActorIdentity(id ?? undefined);
  if (!id) return <span className="hl-face" />;
  const kind = who?.kind ?? (id.startsWith('bot:') ? 'agent' : 'person');
  const name = who?.name ?? (kind === 'agent' ? 'Agent' : 'Person');
  return (
    <span className="hl-face">
      <Avatar decorative kind={kind} name={name} hue={who?.hue} size={22} live={!!running && kind === 'agent'} />
      <span className="sr-only">{`, ${name}`}</span>
    </span>
  );
}

const MARK = { wait: 'hl-mark is-wait', work: 'hl-mark is-work' } as const;

export function HeadList({ rows, now, onGo, listRef }: { rows: readonly HeadRow[]; now: number; onGo: (r: HeadRow) => void; listRef?: RefObject<HTMLUListElement | null> }) {
  const shown = rows.slice(0, LIST_ROWS);
  const rest = rows.length - shown.length;
  return (
    <ul className="hl-drop" ref={listRef}>
      {shown.map((r, i) => {
        const body = (
          <>
            <i className={r.stale ? 'hl-mark is-stale' : MARK[r.kind]}>{r.kind === 'wait' && <span className="sr-only">Waits on you, </span>}</i>
            <span className="hl-line" title={r.line}>
              {stripTitleTags(r.line)}
            </span>
            <Face id={r.who} running={r.running} />
            <span className="hl-age">{ageOf(r.at, now)}</span>
          </>
        );
        const row = r.href ? (
          <Link className="hl-row" href={r.href} onClick={() => onGo(r)}>
            {body}
          </Link>
        ) : (
          <button type="button" className="hl-row" onClick={() => onGo(r)}>
            {body}
          </button>
        );
        const right = r.task ? doneSide(r.task) : undefined;
        const left = r.snooze ? snoozeSide(r.snooze) : undefined;
        // the hairline: between what waits on you and the work
        const rule = i > 0 && r.kind === 'work' && shown[i - 1]!.kind === 'wait';
        return (
          <li key={r.key} data-key={r.key} className={[r.stale && 'is-stale', rule && 'is-after-wait'].filter(Boolean).join(' ') || undefined}>
            {left || right ? (
              <Swipe left={left} right={right}>
                {row}
              </Swipe>
            ) : (
              row
            )}
          </li>
        );
      })}
      {rest > 0 && <li className="hl-foot">{rest} more</li>}
    </ul>
  );
}
