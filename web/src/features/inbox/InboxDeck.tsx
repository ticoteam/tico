import { useNavigate } from '@tanstack/react-router';
import type { CSSProperties } from 'react';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { snoozeTimes } from '@/lib';
import { InboxCard } from './InboxCard';
import type { InboxItem } from './queries';
import { answerLabel, markRead, nativeHref, snooze, type Triage } from './triage';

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

/** The bar under the card, by lane. Threads and Mail: Keep unread or Snooze, then Mark read (sent after the Undo
    window). Tasks: Snooze, then Answer or Approve where it waits; there is no Done. */
export function TriageBar({ item, triage, onStep }: { item: InboxItem; triage: Triage; onStep: DeckProps['onStep'] }) {
  const navigate = useNavigate();
  if (item.lane === 'tasks') {
    const href = nativeHref(item);
    return (
      <div className="ibx-bar" role="toolbar" aria-label="Triage">
        {item.snoozable && <SnoozeButton t={triage} item={item} />}
        <Button variant="primary" disabled={!href} onClick={() => href && void navigate({ href })}>
          {answerLabel(item)}
        </Button>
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

export function InboxDeck({ items, current, triage, onStep, total }: DeckProps) {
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
        <InboxCard key={current.item_ref} item={current} />
      </div>
      <TriageBar item={current} triage={triage} onStep={onStep} />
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
