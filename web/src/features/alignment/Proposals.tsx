import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { SidePanel } from '@/pagekinds';
import { Face, goalNeedsQuery, NameOf, type GoalNeed } from '@/features/company/exports';
import { usePress } from './parts';

/* What waits on the reader about goals, beside the chart (`?panel=proposals`): suggestions are answered in place; a
   goal without a why opens on its row here. */

/** What a need says on its own: the server's line, or for a suggestion, what it suggests. */
export function needSays(n: GoalNeed): string {
  const p = (n.proposal ?? {}) as { kind?: string; payload?: { bets?: { id?: string }[] } };
  if (n.kind !== 'proposal') return n.title;
  const bets = p.payload?.bets ?? [];
  if (p.kind === 'strategy_draft') return bets.length === 1 && !bets[0]?.id ? 'A new bet for the strategy' : 'A change to the strategy';
  if (p.kind === 'strategy_realign') return 'Goals moved to new bets';
  if (p.kind === 'brand_draft') return 'A change to the brand book';
  return n.title;
}

export function Proposals() {
  const press = usePress();
  const q = useQuery(goalNeedsQuery);
  const items = q.data ?? [];
  return (
    <SidePanel title="Proposals" count={items.length || undefined} target="panel:proposals" onClose={() => void press('alignment.closePanel', {})} className="al-drawer">
      {q.isSuccess && !items.length && <p className="al-none">Nothing waits on you</p>}
      {items.map((n) => (
        <NeedItem key={n.id} n={n} />
      ))}
    </SidePanel>
  );
}

const str = (v: unknown) => (typeof v === 'string' ? v : '');

function NeedItem({ n }: { n: GoalNeed }) {
  const press = usePress();
  const p = (n.proposal ?? {}) as { id?: string; reason?: string; proposed_by?: string };
  const say = (decision: 'confirm' | 'reject') => p.id && void press('goals.answer', { proposal: p.id, decision });
  if (n.kind === 'proposal') {
    const kind = str((n.proposal as { kind?: unknown } | undefined)?.kind);
    const open = kind === 'brand_draft' ? { to: '/company/strategy/brand', search: { edit: true } } : kind.startsWith('strategy') ? { to: '/company/strategy', search: {} } : null;
    return (
      <section className="answer is-ask kp-ask" aria-label={needSays(n)} data-target={`proposal:${p.id}`}>
        <p className="an-q">
          <FlowMark />
          <span>{needSays(n)}</span>
        </p>
        {p.reason && (
          <p className="kp-why">
            <Face id={p.proposed_by} size={16} />
            <span>
              <b>
                <NameOf id={p.proposed_by} />
              </b>{' '}
              {p.reason}
            </span>
          </p>
        )}
        <div className="an-row">
          {open && (
            <Link to={open.to as never} search={open.search as never} className="btn btn-quiet">
              Open
            </Link>
          )}
          <Button onClick={() => say('reject')}>Reject</Button>
          <Button onClick={() => say('confirm')}>Accept</Button>
        </div>
      </section>
    );
  }
  if (n.kind === 'vision')
    return (
      <Link to="/company/strategy" className="row need-row">
        <span className="row-title">{n.title}</span>
      </Link>
    );
  const goals = (n.goals ?? []) as { goal_id: string; goal_title: string }[];
  return (
    <section className="al-sec" aria-label={n.title}>
      <h3>{n.title}</h3>
      {goals.map((g) => (
        <Link key={g.goal_id} to="/alignment" search={{ goal: g.goal_id }} className="row need-row">
          <span className="row-title">{g.goal_title}</span>
        </Link>
      ))}
    </section>
  );
}
