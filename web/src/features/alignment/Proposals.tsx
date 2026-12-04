import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { Pill } from '@/kit/Pill';
import { SidePanel } from '@/pagekinds';
import { Face, goalNeedsQuery, NameOf, type GoalNeed, type RecoveryOption } from '@/features/company/exports';
import { usePress } from './parts';

/* What waits on the reader about goals, beside the chart (`?panel=proposals`): suggestions and recoveries are answered
   in place; a KPI to read opens on Growth, a goal without a why on its row here. */

/** What a need says on its own: the server's line, or for a suggestion, what it suggests. */
export function needSays(n: GoalNeed): string {
  const p = (n.proposal ?? {}) as { kind?: string; payload?: { bets?: { id?: string }[] } };
  if (n.kind === 'recovery') return `A recovery for ${n.goal_title || 'a goal'}`;
  if (n.kind !== 'proposal') return n.title;
  const bets = p.payload?.bets ?? [];
  if (p.kind === 'strategy_draft') return bets.length === 1 && !bets[0]?.id ? 'A new bet for the strategy' : 'A change to the strategy';
  if (p.kind === 'strategy_realign') return 'Goals moved to new bets';
  if (p.kind === 'brand_draft') return 'A change to the brand book';
  if (p.kind === 'goal_kpi') return `A KPI for ${n.goal_title || 'a goal'}`;
  if (p.kind === 'kpi_target') return `A target for ${n.kpi_name || 'a KPI'}`;
  if (p.kind === 'kpi_definition') return `A change to ${n.kpi_name || 'a KPI'}`;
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
const growthKpi = (kpi: string) => ({ to: '/company/growth', search: { panel: `kpi:${kpi}` } }) as const;

function NeedItem({ n }: { n: GoalNeed }) {
  const press = usePress();
  const p = (n.proposal ?? {}) as { id?: string; reason?: string; proposed_by?: string; payload?: Record<string, unknown> };
  const say = (decision: 'confirm' | 'reject', option?: number) => p.id && void press('goals.answer', { proposal: p.id, decision, ...(option != null && { option }) });
  if (n.kind === 'recovery') {
    const options = (n.options ?? []) as unknown as RecoveryOption[];
    return (
      <section className="answer is-ask kp-ask" aria-label={needSays(n)} data-target={`proposal:${p.id}`}>
        <p className="an-q">
          <FlowMark />
          <span>{needSays(n)}</span>
        </p>
        {str(p.payload?.evidence) && <p className="kp-why">{str(p.payload?.evidence)}</p>}
        {p.reason && <p className="kp-why">{p.reason}</p>}
        {options.map((o, i) => (
          <div key={i} className="rec-opt">
            <p>
              <b>{o.label}</b>
              {o.pick && <span className="al-none"> Recommended</span>}
            </p>
            {(o.actions ?? []).length > 0 && (
              <ul>
                {(o.actions ?? []).map((a, j) => (
                  <li key={j}>{a.note ? `${a.text}: ${a.note}` : a.text}</li>
                ))}
              </ul>
            )}
            <Button onClick={() => say('confirm', i)}>{options.length > 1 ? `Approve ${i + 1}` : 'Approve'}</Button>
          </div>
        ))}
        <div className="an-row">
          <Button variant="quiet" onClick={() => say('reject')}>
            Reject
          </Button>
        </div>
      </section>
    );
  }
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
  if (n.kind === 'why') {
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
  const kpis = n.kind === 'kpi_stale' ? ((n.kpis ?? []) as { kpi_id: string; kpi_name: string; reason?: string }[]) : n.kpi_id ? [{ kpi_id: n.kpi_id, kpi_name: n.kpi_name ?? '', reason: n.reason }] : [];
  return (
    <>
      {kpis.map((k) => (
        <Link key={k.kpi_id} {...growthKpi(k.kpi_id)} className="row need-row" data-target={`kpi:${k.kpi_id}`}>
          <span className="row-title">
            {k.kpi_name}
            {n.kind === 'kpi_red' && n.goal_title ? ` on ${n.goal_title}` : ''}
          </span>
          {n.kind === 'kpi_red' && <Pill flag>Behind</Pill>}
          {k.reason && <span className="row-age">{k.reason}</span>}
        </Link>
      ))}
    </>
  );
}
