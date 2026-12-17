import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useId, useState } from 'react';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Facts } from '@/kit/LabelValue';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Line, SwitchLine, Word, act, useAdmin } from './parts';
import { cloudMachinesQuery, type CloudCluster, type CloudPool, type CloudPoolBase } from './queries';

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

const PROVIDERS: Record<string, string> = { boat: 'Boat', agent37: 'Agent37', aws: 'AWS' };
const RUNTIMES: Record<string, string> = { vm: 'VM', gvisor: 'gVisor' };

function runtimeLabel(provider: string, runtime: string): string {
  return provider === 'aws' && runtime === 'vm' ? 'EC2' : (RUNTIMES[runtime] ?? runtime);
}

/** A row's name with where it runs beside it: "Base 1", "Boat · VM". */
function RowName({ title, provider, runtime }: { title: string; provider?: string; runtime?: string }) {
  return (
    <span className="cpool-name">
      <span className="row-title">{title}</span>
      {provider && (
        <span className="row-sub">
          {[PROVIDERS[provider] ?? provider, runtime && runtimeLabel(provider, runtime)].filter(Boolean).join(' · ')}
        </span>
      )}
    </span>
  );
}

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
      <RowName title={baseTitle(b)} provider={b.provider} runtime={b.runtime} />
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

/** Sandboxes hold one agent each, so they are one counted row, not a row each. */
function SandboxRow({ sandboxes: s }: { sandboxes: NonNullable<CloudCluster['sandboxes']> }) {
  return (
    <div className={s.awake ? 'row g-cpool-base' : 'row g-cpool-base is-quiet'} data-target="cloud-sandboxes">
      <RowName title="Sandboxes" provider={s.provider} runtime={s.runtime} />
      <span className="row-cell" />
      <span className="cpool-disk">
        <span className="cpool-disk-text">{`${s.awake} awake / ${s.asleep} asleep`}</span>
      </span>
      <span className="row-fig">{plural(s.total, 'bot')}</span>
      <span />
    </div>
  );
}

/** The providers a company can choose among: what HQ offers, and one still enabled after HQ withdrew it, to turn off. */
const choosable = (cluster: CloudCluster | null | undefined) => (cluster?.providers ?? []).filter((p) => p.available || p.enabled);

/** The default provider and a switch for each one besides Boat, which is always on (overflow runs there). The server
    refuses to disable a provider still in use as the default or for heavy work, so its switch says which and is off limits. */
function ClusterLines({ cluster }: { cluster: CloudCluster }) {
  const providers = choosable(cluster);
  return (
    <>
      <Line label="Default provider">
        <Select
          label="Default provider"
          labelHidden
          look="quiet"
          value={cluster.default_provider}
          options={providers.filter((p) => p.enabled).map((p) => ({ value: p.id, label: p.label }))}
          onValueChange={(id) => void act('settings.setCloudCluster', { default_provider: id })}
        />
      </Line>
      {providers.map((p) => {
        if (p.id === 'boat') return null;
        const use =
          p.id === cluster.default_provider ? 'Default' : p.id === cluster.routing.docker_or_heavy_provider ? 'Runs heavy work' : '';
        return (
          <SwitchLine
            key={p.id}
            label={p.label}
            checked={p.enabled}
            disabled={p.enabled && !!use}
            detail={(p.enabled && use) || runtimeLabel(p.id, p.runtime)}
            onChange={(enabled) => void act('settings.setCloudCluster', { providers: { [p.id]: { enabled } } })}
          />
        );
      })}
    </>
  );
}

function poolSummary(pool: CloudPool): string {
  const mode = pool.mode === 'auto' ? `Automatic · min ${pool.min}` : `Fixed · ${pool.count}`;
  return pool.always_on ? `${mode} · Always on` : mode;
}

function PoolLines({ pool }: { pool: CloudPool }) {
  const shown = pool.mode === 'auto' ? pool.min : pool.count;
  const top = Math.max(pool.max, shown, 1);
  const counts = Array.from({ length: top }, (_, i) => ({ value: String(i + 1), label: String(i + 1) }));
  const save = (mode: CloudPool['mode'], count: number) => void act('settings.setCloudBases', { mode, count });
  const pauseMinutes = pool.pause_minutes ?? 30;
  return (
    <>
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
    </>
  );
}

/** Compact Settings disclosure inside the Tico Cloud card: where machines are made, once there is a choice, then scaling
    and idle behavior. Owners and admins change them; others read the summary. */
function CardSettings({ pool, cluster }: { pool?: CloudPool | null; cluster?: CloudCluster | null }) {
  const admin = useAdmin();
  const [open, setOpen] = useState(false);
  const body = useId();
  const multi = cluster && choosable(cluster).length > 1 ? cluster : null;
  if (!pool && !multi) return null;
  const summary = [multi && `Default: ${PROVIDERS[multi.default_provider]}`, pool && poolSummary(pool)].filter(Boolean).join(' · ');
  if (!admin) {
    return (
      <div className="cpool-foot is-readonly">
        <span className="row-sub">{multi ? 'Settings' : 'Scaling'}</span>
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
            {multi && <ClusterLines cluster={multi} />}
            {pool && <PoolLines pool={pool} />}
          </Facts>
        </div>
      )}
    </div>
  );
}

/**
 * Settings > Computers' Tico Cloud cluster card: always open above "Your computers" with minimal chrome.
 * Shows health, working count, each Base (provider, state, disk bar, bots), active overflow machines only while running,
 * the sandboxes as one row, and a compact Settings disclosure. Hidden completely off Tico Cloud (`offered: false`) or
 * before the first Base or sandbox.
 */
export function CloudPoolSummary({ open }: { open?: string }) {
  const { data } = useQuery({ ...cloudMachinesQuery, retry: false });
  const pool = data?.offered ? data.shared?.pool : null;
  const cluster = data?.offered ? data.cluster : null;
  const sandboxes = cluster?.sandboxes?.total ? cluster.sandboxes : null;
  if (!pool && !sandboxes) return null;
  return (
    <section className="cpool-card" aria-label="Tico Cloud" data-target="setting:cloud-pool">
      <div className="cpool-head">
        <span className="cpool-title">
          <span className="row-title">Tico Cloud</span>
          {pool && <span className="row-sub">{pool.working_bots} working</span>}
        </span>
        {pool && (pool.health === 'healthy' ? <Word fine>Healthy</Word> : <Word>{pool.problem || 'Needs a look'}</Word>)}
      </div>
      <div className="cpool-list">
        {pool?.bases.map((b) => (
          <BaseRow key={b.key} b={b} selected={isSelected(open, b.runner_id)} />
        ))}
        {pool?.overflow.map((o) => {
          const selected = isSelected(open, o.runner_id);
          const cls = `row g-cpool-base${selected ? ' is-selected' : ''}`;
          const content = (
            <>
              <RowName title={o.label} provider={o.provider} runtime={o.runtime} />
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
        {sandboxes && <SandboxRow sandboxes={sandboxes} />}
      </div>
      <CardSettings pool={pool} cluster={cluster} />
    </section>
  );
}
