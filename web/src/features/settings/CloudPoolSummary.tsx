import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useId, useState } from 'react';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Facts } from '@/kit/LabelValue';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Line, SwitchLine, Word, act, useAdmin } from './parts';
import { cloudMachinesQuery, type CloudPool, type CloudPoolBase } from './queries';

const STATES: Record<string, string> = {
  running: 'Running',
  starting: 'Starting',
  stopping: 'Pausing',
  stopped: 'Asleep',
  none: 'Not made yet',
  removing: 'Removing',
  failed: 'Failed',
  deleted: 'Being made again',
};

const plural = (n: number, word: string) => `${n} ${n === 1 ? word : `${word}s`}`;

const MODES = [
  { value: 'auto', label: 'Automatic' },
  { value: 'fixed', label: 'Fixed' },
] as const;

/** Short label inside the Tico Cloud card: "Base 1", "Base 2" for default names, or the custom name if renamed. */
function baseTitle(b: CloudPoolBase): string {
  const num = b.key === '_shared' ? 1 : Number(b.key.replace(/^_shared:/, ''));
  const defaultLabel = num === 1 ? 'Shared cloud machine' : `Shared cloud machine ${num}`;
  return !b.label || b.label === defaultLabel ? `Base ${num}` : b.label;
}

function isSelected(open: string | undefined, runnerId: string | null | undefined): boolean {
  return !!runnerId && (open === runnerId || open === `computer:${runnerId}`);
}

function BaseRow({ b, selected }: { b: CloudPoolBase; selected: boolean }) {
  const stateLabel = STATES[b.state] ?? b.state;
  const quiet = b.state !== 'running';
  const hasDisk = b.disk_free_pct !== null && b.disk_free_gb !== null;
  const usedPct = hasDisk ? Math.max(0, Math.min(100, 100 - b.disk_free_pct!)) : 0;
  const warn = !!b.problem || b.low_disk;
  const diskText = b.problem
    ? b.problem
    : hasDisk
      ? `${b.disk_free_gb} GB free${b.low_disk ? ' · low' : ''}`
      : 'No disk reading';
  const cls = `row g-cpool-base${quiet ? ' is-quiet' : ''}${selected ? ' is-selected' : ''}`;
  const content = (
    <>
      <span className="row-title">{baseTitle(b)}</span>
      <span className={b.state === 'running' ? 'row-cell cpool-live' : 'row-cell'}>{stateLabel}</span>
      <span className={warn ? 'cpool-disk is-warn' : 'cpool-disk'}>
        {hasDisk && !b.problem && (
          <span className="cpool-meter" aria-hidden="true">
            <span className={b.low_disk ? 'cpool-meter-fill is-warn' : 'cpool-meter-fill'} style={{ width: `${usedPct}%` }} />
          </span>
        )}
        <span className="cpool-disk-text">{diskText}</span>
      </span>
      <span className="row-fig">{plural(b.bots, 'bot')}</span>
      {b.runner_id ? <Icon name="panel" /> : <span />}
    </>
  );
  if (!b.runner_id) {
    return (
      <div className={cls} data-target={`cloud-base:${b.key}`}>
        {content}
      </div>
    );
  }
  return (
    <Link
      to="/settings/$section"
      params={{ section: 'computers' }}
      search={selected ? {} : { open: `computer:${b.runner_id}` }}
      className={cls}
      data-target={`cloud-base:${b.key}`}
      aria-expanded={selected}
    >
      {content}
    </Link>
  );
}

/** Compact Settings disclosure inside the Tico Cloud card. Owners and admins change scaling & idle behavior. */
function PoolSettings({ pool }: { pool: CloudPool }) {
  const admin = useAdmin();
  const [open, setOpen] = useState(false);
  const body = useId();
  const shown = pool.mode === 'auto' ? pool.min : pool.count;
  const top = Math.max(pool.max, shown, 1);
  const counts = Array.from({ length: top }, (_, i) => ({ value: String(i + 1), label: String(i + 1) }));
  const modeSummary = pool.mode === 'auto' ? `Automatic · min ${pool.min}` : `Fixed · ${pool.count}`;
  const summary = pool.always_on ? `${modeSummary} · Always on` : modeSummary;
  const save = (mode: CloudPool['mode'], count: number) => void act('settings.setCloudBases', { mode, count });
  const pauseMinutes = pool.pause_minutes ?? 30;
  if (!admin) {
    return (
      <div className="cpool-foot is-readonly">
        <span className="row-sub">Scaling</span>
        <span className="row-sub">{summary}</span>
      </div>
    );
  }
  return (
    <div className="cpool-settings">
      <button type="button" className="row g-cpool-foot" aria-expanded={open} aria-controls={body} onClick={() => setOpen((o) => !o)}>
        <span className="cpool-foot-label">
          <Icon name={open ? 'chevdown' : 'chevron'} />
          <span>Settings</span>
        </span>
        <span className="row-sub">{summary}</span>
      </button>
      {open && (
        <div id={body} className="cpool-settings-body">
          <Facts label="Settings">
            <Line label="Scaling">
              <Segmented
                label="Scaling"
                options={MODES}
                value={pool.mode}
                onValueChange={(mode) => save(mode, mode === 'auto' ? pool.min : pool.count)}
              />
              <span className="row-sub">
                {pool.mode === 'auto' ? 'Scales Bases & overflow automatically' : 'Fixed Base count'}
              </span>
            </Line>
            <Line label={pool.mode === 'auto' ? 'Min Bases' : 'Bases'}>
              <Select
                label={pool.mode === 'auto' ? 'Min Bases' : 'Bases'}
                labelHidden
                look="quiet"
                value={String(shown)}
                options={counts}
                onValueChange={(n) => save(pool.mode, Number(n))}
              />
              <span className="row-sub">Max {pool.max} on plan</span>
            </Line>
            <SwitchLine
              label="Always on"
              checked={!!pool.always_on}
              detail={pool.always_on ? '24/7 awake' : `Pauses after ${pauseMinutes}m idle`}
              onChange={(on) => void act('settings.setCloudAlwaysOn', { on })}
            />
            {pool.last_change && (
              <Line label="Last change">
                <span>
                  {pool.last_change.summary} · <Ago at={new Date(pool.last_change.at * 1000)} />
                </span>
              </Line>
            )}
          </Facts>
        </div>
      )}
    </div>
  );
}

/**
 * Settings > Computers' Tico Cloud cluster card: always open above "Your computers" with minimal chrome.
 * Shows health, working count, each Base (state, disk bar, bots), active overflow machines only while running,
 * and a compact Settings disclosure. Hidden completely off Tico Cloud (`offered: false`) or before the first Base.
 */
export function CloudPoolSummary({ open }: { open?: string }) {
  const { data } = useQuery({ ...cloudMachinesQuery, retry: false });
  const pool = data?.offered ? data.shared?.pool : null;
  if (!pool) return null;
  return (
    <section className="cpool-card" aria-label="Tico Cloud" data-target="setting:cloud-pool">
      <div className="cpool-head">
        <span className="cpool-title">
          <span className="row-title">Tico Cloud</span>
          <span className="row-sub">{pool.working_bots} working</span>
        </span>
        {pool.health === 'healthy' ? <Word fine>Healthy</Word> : <Word>{pool.problem || 'Needs a look'}</Word>}
      </div>
      <div className="cpool-list">
        {pool.bases.map((b) => (
          <BaseRow key={b.key} b={b} selected={isSelected(open, b.runner_id)} />
        ))}
        {pool.overflow.map((o) => {
          const selected = isSelected(open, o.runner_id);
          const cls = `row g-cpool-base${selected ? ' is-selected' : ''}`;
          const content = (
            <>
              <span className="row-title">{o.label}</span>
              <span className="row-cell cpool-live">Overflow</span>
              <span className="cpool-disk">Temporary burst</span>
              <span className="row-fig">{o.guests} visiting</span>
              {o.runner_id ? <Icon name="panel" /> : <span />}
            </>
          );
          if (!o.runner_id) {
            return (
              <div key={o.key} className={cls}>
                {content}
              </div>
            );
          }
          return (
            <Link
              key={o.key}
              to="/settings/$section"
              params={{ section: 'computers' }}
              search={selected ? {} : { open: `computer:${o.runner_id}` }}
              className={cls}
              aria-expanded={selected}
            >
              {content}
            </Link>
          );
        })}
      </div>
      <PoolSettings pool={pool} />
    </section>
  );
}
