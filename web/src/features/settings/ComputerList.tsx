import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate } from '@tanstack/react-router';
import { agentsQuery, computerStarts, computersQuery } from '@/features/team/routing';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { ComputerPanel, agentsOnComputer, computerKind, computerState } from './ComputerPanel';
import { agentsWord } from './parts';
import { cloudMachinesQuery } from './queries';

export function ComputerList({ open }: { open?: string }) {
  const { data: computers } = useQuery(computersQuery);
  const { data: roster } = useQuery(agentsQuery);
  const { data: cloud } = useQuery({ ...cloudMachinesQuery, retry: false });
  const navigate = useNavigate();
  if (!computers) return null;
  const live = computers.filter((c) => !c.revoked_at);
  // Look up opened computer across the full list so clicking a Base or Overflow row in Tico Cloud opens its panel.
  const opened = live.find((c) => open === c.id || open === `computer:${c.id}`);
  const pool = cloud?.offered ? cloud.shared?.pool : null;
  const pooledIds = new Set((pool?.bases ?? []).map((b) => b.runner_id).filter(Boolean));
  const shown = pool ? live.filter((c) => !pooledIds.has(c.id) && !c.overflow) : live;
  if (!live.length) return <Empty icon="computer" title="No computers yet" />;
  // runner/ (the old runner package) can be deleted only once the first and last counts are 0.
  const count = (s: string) => live.filter((c) => computerStarts(c) === s).length;
  const activeOverflow = pool ? 0 : live.filter((c) => c.overflow && (c.online || (c.bots?.length ?? 0) > 0)).length;
  return (
    <div className="computer-list">
      {pool && shown.length > 0 && <h3 className="cpool-subhead">Your computers</h3>}
      {!pool && (
        <p className="set-cmd-note" role="status" aria-label="How computers start">
          Starts through the old runner package: {count('old_package')} · through runner_support: {count('runner_support')} · not reported: {count('not_reported')}
        </p>
      )}
      {activeOverflow > 0 && (
        <p className="set-cmd-note" role="status">
          Overflow: {activeOverflow} running (auto)
        </p>
      )}
      {shown.length > 0 && (
        <>
          <div className="tbl-head g-computer" aria-hidden="true">
            <span>Computer</span>
            <span>Kind</span>
            <span>State</span>
            <span>Version</span>
            <span className="is-num">Agents</span>
          </div>
          {shown.map((c) => {
            const selected = opened?.id === c.id;
            const assignedCount = roster ? agentsOnComputer(c, roster).length : 0;
            const agentsLabel = !roster ? '—' : c.overflow ? `${assignedCount} visiting` : agentsWord(assignedCount);
            return (
              <Link
                key={c.id}
                to="/settings/$section"
                params={{ section: 'computers' }}
                search={selected ? {} : { open: `computer:${c.id}` }}
                className={selected ? 'row g-computer is-selected' : 'row g-computer'}
                data-target={selected ? undefined : `computer:${c.id}`}
                aria-expanded={selected}
              >
                <span className="row-title" title={c.label || c.id}>{c.label || c.id}</span>
                <span className="row-cell">{computerKind(c)}</span>
                <span className="row-cell computer-state">{computerState(c)}</span>
                <span className="row-cell" title={c.version || undefined}>{c.version || '—'}</span>
                <span className="row-fig">{agentsLabel}</span>
                <Icon name="panel" />
              </Link>
            );
          })}
        </>
      )}
      {opened && <ComputerPanel id={opened.id} onClose={() => void navigate({ to: '/settings/$section', params: { section: 'computers' }, search: {} })} />}
    </div>
  );
}
