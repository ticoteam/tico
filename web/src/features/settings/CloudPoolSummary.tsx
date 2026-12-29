import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useId, useState } from 'react';
import type { PoolDetail, PoolComputer, PoolChange } from '@/api/schema';
import { useDirectory } from '@/data';
import { computersQuery, machineLabel, type Computer } from '@/features/team/routing';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Facts } from '@/kit/LabelValue';
import { Pill } from '@/kit/Pill';
import { SectionHead } from '@/kit/SectionHead';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Line, SwitchLine, Verb, Word, act, agentsWord, useAdmin } from './parts';
import { burstAutoscaleQuery, cloudMachinesQuery, pooledIds, poolsQuery, type CloudCluster, type CloudPool, type CloudPoolBase, type HybridCloud } from './queries';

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

const MODES = [
  { value: 'off', label: 'Off' },
  { value: 'auto', label: 'Automatic' },
  { value: 'fixed', label: 'Fixed' },
] as const;

function isSelected(open: string | undefined, runnerId: string | null | undefined): boolean {
  return !!runnerId && (open === runnerId || open === `computer:${runnerId}`);
}

function MachineRow({ b, selected, draining, blocked, paused }: { b: CloudPoolBase; selected: boolean; draining?: boolean; blocked?: string; paused?: boolean }) {
  const stateLabel = paused ? 'Paused' : STATES[b.state] ?? b.state;
  const quiet = paused || b.state !== 'running' && b.state !== 'Online';
  const hasDisk = b.disk_free_pct !== null;
  const usedPct = hasDisk ? Math.max(0, Math.min(100, 100 - b.disk_free_pct!)) : 0;
  const warn = !!b.problem || b.low_disk;
  const diskText = b.problem
    ? b.problem
    : b.disk_free_gb !== null
      ? `${b.disk_free_gb} GB free`
      : 'No disk reading';
  const cls = `row g-cpool-base${quiet ? ' is-quiet' : ''}${selected ? ' is-selected' : ''}`;
  const content = (
    <>
      <RowName title={machineLabel(b.label || 'Tico machine')} provider={b.provider} runtime={b.runtime} />
      <span className={quiet ? 'row-cell' : 'row-cell cpool-live'}>
        {stateLabel}
        {draining && <Pill flag>Draining</Pill>}
        {blocked && <span className="row-sub">{blocked}</span>}
      </span>
      <span className={warn ? 'cpool-disk is-warn' : 'cpool-disk'}>
        {hasDisk && !b.problem && (
          <span className="cpool-meter" aria-hidden="true">
            <span className={b.low_disk ? 'cpool-meter-fill is-warn' : 'cpool-meter-fill'} style={{ width: `${usedPct}%` }} />
          </span>
        )}
        <span className="cpool-disk-text">{diskText}</span>
        {b.low_disk && <Pill flag>Low disk</Pill>}
      </span>
      <span className="row-fig">{agentsWord(b.bots)}</span>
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
      data-target={selected ? undefined : `computer:${b.runner_id}`}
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
      <span className="row-fig">{agentsWord(s.total)}</span>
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

function reading(m: PoolComputer, computer?: Computer): CloudPoolBase {
  const disk = computer?.readiness?.disk;
  const free = disk?.free_bytes;
  const pct = free != null && disk?.total_bytes ? 100 * free / disk.total_bytes : null;
  return {
    key: m.runner_id, runner_id: m.runner_id, label: m.label || m.runner_id,
    state: m.online ? 'Online' : 'Offline', bots: computer?.bots?.length ?? 0,
    disk_free_gb: free == null ? null : Math.round(free / 2 ** 30 * 10) / 10,
    disk_free_pct: pct, low_disk: false, problem: '',
  };
}

const counts = Array.from({ length: 9 }, (_, i) => ({ value: String(i), label: String(i) }));

/** What Decide reads when it moves agents between the Pool's computers (backend/pool_keeper.py). */
function GuidanceLine({ pool }: { pool: PoolDetail }) {
  return (
    <Line label="Guidance">
      <Field key={pool.guidance} label="Guidance" labelHidden area defaultValue={pool.guidance} maxLength={1000}
        placeholder="Keep QA agents off studio"
        onCommit={(v) => v.trim() !== pool.guidance && void act('settings.updatePool', { pool: pool.id, guidance: v.trim() })} />
    </Line>
  );
}

function PoolLines({ pool, cloud, linked }: { pool: PoolDetail; cloud?: CloudPool | null; linked: boolean }) {
  const { data: burst } = useQuery({ ...burstAutoscaleQuery, enabled: linked, retry: false });
  const mode = pool.tico_machines_mode;
  const auto = mode === 'auto';
  const count = auto ? pool.tico_machines_min : pool.tico_machines_count;
  const save = (change: PoolChange) => void act('settings.updatePool', { pool: pool.id, ...change });
  return (
    <>
      <Line label="Tico machines">
        <Segmented label="Scaling" options={MODES} value={mode}
          onValueChange={(tico_machines_mode) => save({ tico_machines_mode })} />
      </Line>
      {mode !== 'off' && (
        <Line label={auto ? 'Min' : 'Count'}>
          <Select label={auto ? 'Min' : 'Count'} labelHidden look="quiet" value={String(count)} options={counts}
            onValueChange={(n) => save(auto ? { tico_machines_min: Number(n) } : { tico_machines_count: Number(n) })} />
        </Line>
      )}
      <SwitchLine label="Always on" checked={pool.always_on}
        detail={pool.always_on ? '24/7 awake' : `Pauses after ${pool.pause_minutes ?? 30}m idle`}
        onChange={(always_on) => save({ always_on })} />
      <SwitchLine label="Burst overflow" checked={pool.burst_enabled} onChange={(burst_enabled) => save({ burst_enabled })} />
      {/* On a linked server the switch turns on what overflow needs; one set before that, or undone from the CLI, borrows nothing. */}
      {linked && pool.burst_enabled && burst?.enabled === false && (
        <Line label="Overflow machines">
          <Word>Off for the company</Word>
          <Verb onClick={() => save({ burst_enabled: true })}>Turn on</Verb>
        </Line>
      )}
      {cloud?.last_change && (
        <Line label="Last change">
          <span>{cloud.last_change.summary} · <Ago at={new Date(cloud.last_change.at * 1000)} /></span>
        </Line>
      )}
    </>
  );
}

function poolSummary(pool: PoolDetail) {
  const mode = pool.tico_machines_mode;
  const auto = mode === 'auto';
  const count = auto ? pool.tico_machines_min : pool.tico_machines_count;
  return auto ? `Automatic · min ${count}` : mode === 'fixed' ? `Fixed · ${count}` : 'Off';
}

function PoolSettings({ pool, cloud, cluster, admin, mode }: {
  pool?: PoolDetail;
  mode?: HybridCloud['mode'];
  cloud?: CloudPool | null;
  cluster?: CloudCluster | null;
  admin: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const body = useId();
  const multi = cluster && choosable(cluster).length > 1 ? cluster : null;
  // With no company linked there are no Tico machines to set: only an empty Pool still has something here, its removal.
  const machines = mode === 'standalone' ? undefined : pool;
  const removable = !!pool && !pool.is_default && !pool.bot_count && !pool.members.length;
  if (!machines && !multi && !(admin && pool)) return null;
  const summary = [multi && `Default: ${PROVIDERS[multi.default_provider]}`, machines && poolSummary(machines)].filter(Boolean).join(' · ');
  if (!admin) return <div className="cpool-foot is-readonly"><span>Tico machines</span><span>{summary}</span></div>;
  return (
    <div className="cpool-settings">
      <button type="button" className="row g-cpool-foot" aria-expanded={open} aria-controls={body} onClick={() => setOpen(!open)}>
        <span className="cpool-foot-label"><Icon name={open ? 'chevdown' : 'chevron'} />Settings</span>
        <span className="row-sub">{summary}</span>
      </button>
      {open && (
        <div id={body} className="cpool-settings-body">
          {(multi || pool) && (
            <Facts label="Settings">
              {multi && <ClusterLines cluster={multi} />}
              {machines && <PoolLines pool={machines} cloud={cloud} linked={mode === 'hybrid'} />}
              {pool && <GuidanceLine pool={pool} />}
            </Facts>
          )}
          {pool && removable && (
            <>
              <Button onClick={() => setConfirm(true)}>Delete pool</Button>
              <Dialog open={confirm} onOpenChange={setConfirm} alert title={`Delete ${pool.name}?`}
                actions={<>
                  <Button onClick={() => setConfirm(false)}>Cancel</Button>
                  <Button variant="primary" onClick={async () => { await act('settings.deletePool', { pool: pool.id }); }}>Delete pool</Button>
                </>} />
            </>
          )}
        </div>
      )}
    </div>
  );
}

function NewPool() {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState('');
  return (
    <>
      <Button icon="plus" onClick={() => { setName(''); setOpen(true); }}>New pool</Button>
      <Dialog open={open} onOpenChange={setOpen} title="New pool" actions={<>
        <Button onClick={() => setOpen(false)}>Cancel</Button>
        <Button variant="primary" disabled={!name.trim() || name.trim().length > 100} onClick={async () => {
          if (await act('settings.createPool', { name: name.trim() })) setOpen(false);
        }}>Create pool</Button>
      </>}>
        <Field label="Name" value={name} onValueChange={setName} autoFocus />
      </Dialog>
    </>
  );
}

/** What a self-hosted company's cloud machines wait for, and the word on its billing link when paying clears it. */
const WAITS: Record<string, { text: string; pay?: string }> = {
  needs_public_url: { text: 'Linked as a local server — add a public HTTPS address to enable Cloud Burst.' },
  payment_method_required: {
    text: 'Add a payment method in Tico Cloud to turn on Cloud Burst (not needed to run Tico on your own computers).',
    pay: 'Add payment method',
  },
  frozen: { text: 'Cloud burst paused (out of Tico Cloud credit) — your own computers keep running.', pay: 'Add credit' },
  hub_url_mismatch: {
    text: 'Cloud burst paused: Tico Cloud has a different public address for this server. Check its public URL and verify it again.',
  },
};

/** One quiet line under Pools: cloud machines are an extra here, and never a condition for the company's own computers. */
function HybridNote({ hybrid }: { hybrid: HybridCloud }) {
  if (hybrid.mode === 'standalone') {
    return (
      <p className="set-cmd-note">
        Optional: link a Tico Cloud company in{' '}
        <Link to="/settings/$section" params={{ section: 'general' }}>Settings › General</Link>
        {' '}to burst busy queues onto Tico Cloud machines — never required to run Tico on your own computers.
      </p>
    );
  }
  const wait = hybrid.mode === 'hybrid' ? WAITS[hybrid.reason] : undefined;
  if (!wait) return null;
  const pay = wait.pay && hybrid.billing_url?.startsWith('https://') ? hybrid.billing_url : null;
  return (
    <p className="set-cmd-note" role="status" aria-label="Cloud Burst">
      {wait.text}
      {pay && <>{' '}<a className="verb" href={pay} target="_blank" rel="noreferrer">{wait.pay}</a></>}
    </p>
  );
}

export function CloudPoolSummary({ open }: { open?: string }) {
  const admin = useAdmin();
  const { data: pools, isError } = useQuery(poolsQuery);
  const { data: computers = [] } = useQuery(computersQuery);
  const { data, isPending } = useQuery({ ...cloudMachinesQuery, retry: false });
  const working = useDirectory((d) => d.actors.filter((a) => a.kind === 'agent' && a.working).map((a) => a.slug));
  if (!pools) return isError ? <p role="alert">Couldn’t load Pools.</p> : null;
  const cluster = data?.offered ? data.cluster : null;
  const sandboxes = cluster?.sandboxes?.total ? cluster.sandboxes : null;
  const standaloneCluster = !pools.some((p) => p.is_default) && (sandboxes || choosable(cluster).length > 1);
  if (!admin && !pools.length && !standaloneCluster) return null;
  const shared = data?.shared?.pool;
  const taken = pooledIds(pools, shared);
  const available = computers.filter((c) => !taken.has(c.id) && !c.overflow && (!c.cloud_machine || c.cloud_machine.shared));
  const byId = new Map(computers.map((c) => [c.id, c]));
  const bases = new Map(shared?.bases.map((b) => [b.runner_id, b]));
  return (
    <>
      <SectionHead name="Pools" actions={admin && <NewPool />} />
      {admin && data?.hybrid && <HybridNote hybrid={data.hybrid} />}
      {standaloneCluster && (
        <section className="cpool-card" aria-label="Tico machines" data-target="setting:cloud-pool">
          {sandboxes && <SandboxRow sandboxes={sandboxes} />}
          <PoolSettings cluster={cluster} admin={admin} />
        </section>
      )}
      {pools.map((pool) => {
        const cloud = pool.is_default ? shared : null;
        const own = pool.members.filter((m) => m.tier === 0);
        const tico = pool.members.filter((m) => m.tier === 1);
        const pending = cloud?.bases.filter((b) => !b.runner_id) ?? [];
        const active = pool.bots.filter((slug) => working?.includes(slug)).length;
        const healthy = pool.members.some((m) => m.online && !m.draining) || cloud?.health === 'healthy';
        const row = (m: PoolComputer) => (
          <MachineRow key={m.runner_id} b={bases.get(m.runner_id) ?? reading(m, byId.get(m.runner_id))}
            draining={m.draining} blocked={m.blocked} paused={byId.get(m.runner_id)?.turns_at_once === 0} selected={isSelected(open, m.runner_id)} />
        );
        return (
          <section key={pool.id} className="cpool-card" aria-label={pool.name} data-target={pool.is_default ? 'setting:cloud-pool' : `pool:${pool.id}`}>
            <div className="cpool-head">
              <span className="cpool-title">
                <span className="row-title">{pool.name}</span>
                <span className="row-sub">{working ? active : cloud?.working_bots ?? 0} working · {pool.bot_count} assigned</span>
              </span>
              {cloud?.problem ? <Word>{cloud.problem.replaceAll('Shared cloud machine', 'Tico machine')}</Word>
                : healthy ? <Word fine>Healthy</Word> : <Word>{pool.members.length ? 'No available machines' : 'Empty'}</Word>}
            </div>
            <div className="cpool-list">
              <div className="cpool-head">
                <span className="row-sub">Your machines</span>
                {admin && <Select label="Add machine" labelHidden look="quiet" placeholder="Add machine" value={null}
                  disabled={!available.length} options={available.map((c) => ({ value: c.id, label: machineLabel(c.label || c.id) }))}
                  onValueChange={(computer) => void act('settings.addPoolMember', { pool: pool.id, computer })} />}
              </div>
              {own.map(row)}
              {(tico.length > 0 || pending.length > 0) && <div className="cpool-head"><span className="row-sub">Tico machines</span></div>}
              {tico.map(row)}
              {pending.map((b) => <MachineRow key={b.key} b={b} selected={false} />)}
              {cloud?.overflow.map((o) => {
                const selected = isSelected(open, o.runner_id);
                const cls = `row g-cpool-base${selected ? ' is-selected' : ''}`;
                const content = <>
                  <RowName title={o.label} provider={o.provider} runtime={o.runtime} />
                  <span className="row-cell cpool-live">{o.runner_id && byId.get(o.runner_id)?.turns_at_once === 0 ? 'Paused' : 'Overflow'}</span>
                  <span className="cpool-disk">Temporary burst</span>
                  <span className="row-fig">{o.guests} visiting</span>
                  {o.runner_id && <Icon name="panel" />}
                </>;
                return o.runner_id ? (
                  <Link key={o.key} to="/settings/$section" params={{ section: 'computers' }}
                    search={selected ? {} : { open: `computer:${o.runner_id}` }} className={cls} aria-expanded={selected}>
                    {content}
                  </Link>
                ) : <div key={o.key} className={cls}>{content}</div>;
              })}
              {pool.is_default && sandboxes && <SandboxRow sandboxes={sandboxes} />}
            </div>
            {/* What a Pool may set depends on the kind of server; a read that fails leaves the controls. */}
            {!isPending && <PoolSettings pool={pool} admin={admin} mode={data?.hybrid?.mode} cloud={cloud} cluster={pool.is_default ? cluster : null} />}
          </section>
        );
      })}
    </>
  );
}
