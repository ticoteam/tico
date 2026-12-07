import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useState, type CSSProperties } from 'react';
import { answerAsk, askKey, holdQuery, taskDetailQuery } from '@/features/task/exports';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { InboxCard } from './InboxCard';
import type { InboxItem } from './queries';
import { answeredHere, answerLabel, inlineOf, markRead, nativeHref, snooze, snoozeTimes, unsnooze, type Triage } from './triage';

/** How many cards' edges show under the one on top. */
const EDGES = 2;

export interface DeckProps {
  items: readonly InboxItem[];
  current: InboxItem | undefined;
  triage: Triage;
  /** Move on without a write (Keep unread), or back. */
  onStep: (by: 1 | -1) => void;
  /** How many wait in this view (the server's count, less what is pending here): the "n of N" under the card. */
  total?: number;
  /** The view it is in: a snoozed card is brought back from Snoozed. */
  section?: 'main' | 'snoozed';
}

function SnoozeButton({ t, item }: { t: Triage; item: InboxItem }) {
  return (
    <Drop trigger={<Button icon="clock">Snooze</Button>} side="top" align="start">
      {snoozeTimes().map((s) => (
        <MenuItem key={s.label} label={s.label} onSelect={() => void snooze(t, item, s.until)} />
      ))}
    </Drop>
  );
}

/** Push back's words: the ask goes back to whoever asked, as changes asked. */
export const PUSH_BACK = "I don't have enough context to act on this. Please clarify what you're asking and try again if you still need me.";

/** The bar under the card, by lane. Threads and Mail: Keep unread or Snooze, then Mark read (sent after the Undo
    window). Tasks: an ask Snooze and Push back (Approve is on the card); a hold or a request Snooze (its answers are
    on the card), a hold whose review task is not there Review where it waits; anything else Snooze, then Answer or
    Review where it waits (a task: Open task, its share is decided there). In the Snoozed view, Unsnooze. */
export function TriageBar({ item, triage, onStep, section }: { item: InboxItem; triage: Triage; onStep: DeckProps['onStep']; section?: DeckProps['section'] }) {
  const navigate = useNavigate();
  const [pushing, setPushing] = useState(false);
  const inline = inlineOf(item);
  const asked = inline === 'ask' ? item.requirement_id : undefined;
  // Push back answers the version of the ask's page the person was shown: its task, read first
  const detail = useQuery({ ...taskDetailQuery(item.task_id), enabled: !!asked && !!item.task_id }).data;
  // a held write is reviewed on its card when its review task is there; else where it waits
  const hold = useQuery({ ...holdQuery(item.hold_id ?? ''), enabled: inline === 'hold' && !!item.hold_id });
  const holdAway = inline === 'hold' && (hold.isError || (!!hold.data && !hold.data.task_id));
  if (section === 'snoozed')
    return (
      <div className="ibx-bar" role="toolbar" aria-label="Triage">
        <Button variant="primary" icon="clock" onClick={() => void unsnooze(triage, item)}>
          Unsnooze
        </Button>
      </div>
    );
  if (item.lane === 'tasks') {
    const away = !inline || holdAway;
    if (!away && (inline === 'hold' || inline === 'request') && !item.snoozable) return null;
    const href = nativeHref(item);
    const pushBack = async () => {
      if (!detail || !asked) return;
      setPushing(true);
      const ok = await answerAsk(item.task_id!, asked, 'no', PUSH_BACK, null, askKey(detail, asked)).then(
        () => true,
        () => false,
      );
      setPushing(false);
      void answeredHere(triage, item, ok);
    };
    return (
      <div className="ibx-bar" role="toolbar" aria-label="Triage">
        {item.snoozable && <SnoozeButton t={triage} item={item} />}
        {inline === 'ask' ? (
          <Button icon="reply" busy={pushing} disabled={!detail} onClick={() => void pushBack()}>
            Push back
          </Button>
        ) : away ? (
          <Button variant="primary" disabled={!href} onClick={() => href && void navigate({ href })}>
            {answerLabel(item)}
          </Button>
        ) : null}
      </div>
    );
  }
  return (
    <div className="ibx-bar" role="toolbar" aria-label="Triage">
      <Button onClick={() => onStep(1)}>Keep unread</Button>
      <SnoozeButton t={triage} item={item} />
      <Button variant="primary" icon="check" onClick={() => markRead(triage, item, item.lane === 'mail')}>
        {item.lane === 'mail' ? 'Mark read & archive' : 'Mark read'}
      </Button>
    </div>
  );
}

export function InboxDeck({ items, current, triage, onStep, total, section }: DeckProps) {
  if (!current) return <Empty icon="inbox" title="Nothing waiting on you" />;
  const at = items.indexOf(current);
  const under = Math.min(EDGES, Math.max(0, items.length - at - 1));
  const of = Math.max(total ?? 0, items.length);
  return (
    <div className="ibx-deck">
      <div className="ibx-stack" data-under={under}>
        {Array.from({ length: under }, (_, i) => (
          <div key={i} className="ibx-edge" style={{ '--i': under - i } as CSSProperties} aria-hidden="true" />
        ))}
        <InboxCard key={current.item_ref} item={current} triage={triage} />
      </div>
      <TriageBar item={current} triage={triage} onStep={onStep} section={section} />
      <div className="ibx-under">
        <IconButton icon="chevron" label="Back" size="sm" quiet className="ibx-back" disabled={at <= 0} onClick={() => onStep(-1)} />
        <span aria-live="polite">
          {at + 1} of {of}
        </span>
        <IconButton icon="chevron" label="Next" size="sm" quiet disabled={at >= items.length - 1} onClick={() => onStep(1)} />
      </div>
    </div>
  );
}
