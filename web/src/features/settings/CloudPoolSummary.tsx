import { useQuery } from '@tanstack/react-query';
import { useId, useState } from 'react';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Facts } from '@/kit/LabelValue';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Line, Word, act, useAdmin } from './parts';
import { cloudMachinesQuery, type CloudPool, type CloudPoolBase } from './queries';

const STATES: Record<string, string> = {
  running: 'Running',
  starting: 'Starting',
  stopping: 'Pausing',
  stopped: 'Asleep',
  none: 'Made with its first work',
  removing: 'Being emptied and removed',
  failed: 'Failed',
  deleted: 'Being made again',
};

const plural = (n: number, word: string) => `${n} ${n === 1 ? word : `${word}s`}`;

const MODES = [
  { value: 'auto', label: 'Automatic' },
  { value: 'fixed', label: 'Fixed' },
] as const;

function baseLine(b: CloudPoolBase): string {
  const disk = b.disk_free_pct === null ? null : `${b.disk_free_pct}% disk free${b.disk_free_gb === null ? '' : ` (${b.disk_free_gb} GB)`}`;
  return [STATES[b.state] ?? b.state, plural(b.bots, 'bot'), disk].filter(Boolean).join(' · ');
}

/** Owners and admins: who chooses how many Bases run. Automatic keeps at least a floor; Fixed keeps a number. */
function Advanced({ pool }: { pool: CloudPool }) {
  const shown = pool.mode === 'auto' ? pool.min : pool.count;
  const top = Math.max(pool.max, shown, 1);
  const counts = Array.from({ length: top }, (_, i) => ({ value: String(i + 1), label: String(i + 1) }));
  const save = (mode: CloudPool['mode'], count: number) => void act('settings.setCloudBases', { mode, count });
  return (
    <details className="set-more cpool-adv">
      <summary>Advanced</summary>
      <Facts label="Advanced">
        <Line label="Bases">
          <Segmented
            label="Bases"
            options={MODES}
            value={pool.mode}
            onValueChange={(mode) => save(mode, mode === 'auto' ? pool.min : pool.count)}
          />
        </Line>
        <Line label={pool.mode === 'auto' ? 'Keep at least' : 'Number of Bases'}>
          <Select
            label={pool.mode === 'auto' ? 'Keep at least' : 'Number of Bases'}
            labelHidden
            look="quiet"
            value={String(shown)}
            options={counts}
            onValueChange={(n) => save(pool.mode, Number(n))}
          />
        </Line>
      </Facts>
    </details>
  );
}

/**
 * Settings > Computers' one row for the company's shared cloud compute: Automatic or Fixed N, healthy or what needs a
 * look, the bots working, the Bases and the overflow running. Opened, each Base, the overflow machines and the last
 * change of the count and why; owners and admins also get Advanced. Nothing at all off Tico Cloud (`shared` is null)
 * or before the first shared Base (`pool` is null), so a self-hosted company sees no trace of it.
 */
export function CloudPoolSummary() {
  const { data } = useQuery({ ...cloudMachinesQuery, retry: false });
  const admin = useAdmin();
  const [open, setOpen] = useState(false);
  const body = useId();
  const pool = data?.offered ? data.shared?.pool : null;
  if (!pool) return null;
  const mode = pool.mode === 'auto' ? 'Automatic' : `Fixed ${pool.count}`;
  const running = [plural(pool.count, 'Base'), pool.overflow_running > 0 && `${pool.overflow_running} overflow running`].filter(Boolean).join(', ');
  const change = pool.last_change;
  return (
    <div className="cpool" data-target="setting:cloud-pool">
      <button type="button" className="row g-cpool" aria-expanded={open} aria-controls={body} onClick={() => setOpen((o) => !o)}>
        <span className="row-title">Cloud compute · {mode}</span>
        <span className="cpool-sum">
          {pool.health === 'healthy' ? <Word fine>Healthy</Word> : <Word>{pool.problem || 'Needs a look'}</Word>}
          <span className="row-sub">
            {plural(pool.working_bots, 'bot')} working · {running}
          </span>
        </span>
        <Icon name={open ? 'chevdown' : 'chevron'} />
      </button>
      {open && (
        <div id={body} className="cpool-body">
          <Facts label="Cloud compute">
            {pool.bases.map((b) => (
              <Line key={b.key} label={b.label} target={`cloud-base:${b.key}`}>
                {baseLine(b)}
                {b.problem ? <Word>{b.problem}</Word> : b.low_disk && <Word>Nearly out of disk</Word>}
              </Line>
            ))}
            {pool.overflow.map((o) => (
              <Line key={o.key} label={o.label}>
                Overflow · {o.guests > 0 ? `${plural(o.guests, 'bot')} visiting` : 'idle'}
              </Line>
            ))}
            {change && (
              <Line label="Last change">
                {change.summary} · <Ago at={new Date(change.at * 1000)} />
              </Line>
            )}
          </Facts>
          {admin && <Advanced pool={pool} />}
        </div>
      )}
    </div>
  );
}
