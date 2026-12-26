import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate } from '@tanstack/react-router';
import { agentsQuery, computersQuery, machineLabel } from '@/features/team/routing';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { SectionHead } from '@/kit/SectionHead';
import { ComputerPanel, agentsOnComputer, computerKind, computerState } from './ComputerPanel';
import { agentsWord } from './parts';
import { cloudMachinesQuery, pooledIds, poolsQuery } from './queries';

export function ComputerList({ open }: { open?: string }) {
  const { data: computers } = useQuery(computersQuery);
  const { data: roster } = useQuery(agentsQuery);
  const { data: cloud } = useQuery({ ...cloudMachinesQuery, retry: false });
  const { data: pools } = useQuery(poolsQuery);
  const navigate = useNavigate();
  if (!computers) return null;
  const live = computers.filter((c) => !c.revoked_at);
  const opened = live.find((c) => open === c.id || open === `computer:${c.id}`);
  const pool = !!pools?.length;
  const taken = pooledIds(pools ?? [], cloud?.shared?.pool);
  const shown = live.filter((c) => !taken.has(c.id) && !(pool && c.overflow));
  if (!live.length) return <Empty icon="computer" title="No computers yet" />;
  const activeOverflow = pool ? 0 : live.filter((c) => c.overflow && (c.online || (c.bots?.length ?? 0) > 0)).length;
  return (
    <div className="computer-list">
      {pool && shown.length > 0 && <SectionHead name="Your computers" />}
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
            const state = computerState(c);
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
                <span className="row-title" title={machineLabel(c.label || c.id)}>{machineLabel(c.label || c.id)}</span>
                <span className="row-cell" title={computerKind(c)}>
                  {computerKind(c)}
                </span>
                <span className="row-cell computer-state" title={state}>{state}</span>
                <span className="row-cell" title={c.version || undefined}>{c.version || '—'}</span>
                <span className="row-fig">{agentsLabel}</span>
                <Icon name="panel" />
              </Link>
            );
          })}
        </>
      )}
      {opened && <ComputerPanel key={opened.id} id={opened.id} onClose={() => void navigate({ to: '/settings/$section', params: { section: 'computers' }, search: {} })} />}
    </div>
  );
}
