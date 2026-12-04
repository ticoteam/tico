import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { KpiDetail, KpiReadingView } from '@/api/schema';
import { useActorIdentity, useIdentities } from '@/data/directory';
import { amount, Face, goalsTreeQuery, NameOf } from '@/features/company/exports';
import { Button } from '@/kit/Button';
import { LineChart } from '@/kit/Chart';
import { DatePick } from '@/kit/DatePick';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { Select } from '@/kit/Select';
import { fmtDate } from '@/lib';
import { ReadFault, SidePanel } from '@/pagekinds';
import { usePress } from './parts';
import { kpiQuery, placedKpisQuery, type GrowthRole, type PlacedKpi } from './queries';

/* A KPI opened beside Growth (`?panel=kpi:<id>`), its form (`kpi-edit:<id>`), a new one (`kpi-new`, or `kpi-new:<goal>`
   on a goal) and its place in the KPI tree (`kpi-place:<id>`): the web's one place to add a KPI, log a reading, change
   one, set its target and by-when, or its role. */

const FLAGS: Record<string, string> = { red: 'Behind', yellow: 'At risk' };
const flag = (status: string | null | undefined) => (status ? FLAGS[status] : undefined);

/** Which KPI panel `panel` names, if any: `kpi:`, `kpi-edit:` or `kpi-place:` and its id, or `kpi-new` and the goal it
    goes on (`kid` is that goal's id, or ""). */
export function kpiPanelOf(panel: string | undefined): { kind: 'kpi' | 'kpi-edit' | 'kpi-place' | 'kpi-new'; kid: string } | null {
  const fresh = /^kpi-new(?::(\S*))?$/.exec(panel ?? '');
  if (fresh) return { kind: 'kpi-new', kid: fresh[1] ?? '' };
  const m = /^(kpi|kpi-edit|kpi-place):(\S+)$/.exec(panel ?? '');
  return m ? { kind: m[1] as 'kpi' | 'kpi-edit' | 'kpi-place', kid: m[2]! } : null;
}

export function KpiPanels({ panel }: { panel: string | undefined }) {
  const p = kpiPanelOf(panel);
  if (!p) return null;
  if (p.kind === 'kpi-new') return <KpiForm key={`new:${p.kid}`} goal={p.kid || null} />;
  if (p.kind === 'kpi-edit') return <KpiEdit key={p.kid} kid={p.kid} />;
  if (p.kind === 'kpi-place') return <KpiPlace key={p.kid} kid={p.kid} />;
  return <KpiPanel key={p.kid} kid={p.kid} />;
}

/** Who or what recorded a reading: a teammate's face and name, or, for Tico's own readings from a connected tool, the
    tool's mark and name. */
function From({ r, when }: { r: KpiReadingView; when: string }) {
  const a = useActorIdentity(r.actor_id);
  // A teammate's id is 'human:<id>' or 'bot:<slug>'; Tico's own readings carry its bare system id.
  const mate = a ?? (r.actor_id?.includes(':') ? { name: r.actor_name || r.actor_id.slice(r.actor_id.indexOf(':') + 1), kind: r.actor_id.startsWith('bot:') ? 'agent' : 'person' } : null);
  const name = mate?.name ?? (r.source || r.actor_name || 'Tico');
  const says = mate ? `${mate.name}, ${mate.kind === 'agent' ? 'at its check-in' : 'by hand'}` : name;
  return (
    <span className="kr-src" title={`Reads it: ${says}`}>
      {mate ? (
        <Face id={r.actor_id} size={16} />
      ) : (
        <span className="src-tool" aria-hidden="true">
          <Icon name="link" />
        </span>
      )}
      <span>{name}</span>
      <i>{when}</i>
    </span>
  );
}

function KpiPanel({ kid }: { kid: string }) {
  const q = useQuery(kpiQuery(kid));
  const press = usePress();
  const [draft, setDraft] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const close = () => void press('growth.closePanel', {});
  const d = q.data;
  const save = async () => {
    const value = Number(draft);
    if (draft == null || draft.trim() === '' || !Number.isFinite(value)) return;
    setDraft(null);
    setAdding(true);
    try {
      await press('kpis.addReading', { kpi: kid, value });
    } finally {
      setAdding(false);
    }
  };
  if (!d)
    return (
      <SidePanel title="KPI" target={`kpi:${kid}`} className="kpi-pnl" onClose={close}>
        {q.isError ? <ReadFault what="This KPI" reads={[q]} /> : <p className="rail-sec pt-none">Loading</p>}
      </SidePanel>
    );
  const k = d.kpi;
  const link = d.links[0];
  return (
    <SidePanel
      title={k.name}
      target={`kpi:${kid}`}
      className="kpi-pnl"
      onClose={close}
      actions={
        d.may_edit && (
          <Menu trigger={<IconButton icon="more" label="More" quiet />}>
            <MenuItem label="Place in tree" onSelect={() => void press('kpis.openPlace', { kpi: kid })} />
          </Menu>
        )
      }
      foot={
        d.may_edit && (
          <>
            <Button onClick={() => void press('kpis.openForm', { kpi: kid })}>Edit</Button>
            <Button variant="quiet" onClick={() => void press('kpis.archive', { kpi: kid })}>
              Archive
            </Button>
          </>
        )
      }
    >
      <section className="rail-sec">
        <div className="pnl-fig">
          <b>{k.latest ? amount(k.latest.value, k.unit) : 'No reading'}</b>
          {link?.target != null && <span>of {amount(link.target, k.unit)}</span>}
          {flag(k.status) && <Pill flag>{flag(k.status)}</Pill>}
        </div>
        <KpiChart d={d} />
        {link && (
          <div className="fact">
            <span>Goal</span>
            <span className="fact-v">{link.goal_title}</span>
          </div>
        )}
        {link?.target_label && (
          <div className="fact">
            <span>Target</span>
            <span className="fact-v">{link.target_label}</span>
          </div>
        )}
        {link?.deadline && (
          <div className="fact">
            <span>By</span>
            <span className="fact-v">{fmtDate(link.deadline)}</span>
          </div>
        )}
        <div className="fact">
          <span>Reads it</span>
          <span className="fact-v fact-clip">
            <Face id={k.owner_id} />
            <NameOf id={k.owner_id} />
          </span>
        </div>
      </section>
      <section className="rail-sec" aria-label="Readings">
        <h3>
          Readings
          {d.may_log && <IconButton icon="plus" label="Add reading" quiet size="sm" onClick={() => setDraft('')} />}
        </h3>
        {draft != null && (
          <form
            className="went"
            onSubmit={(e) => {
              e.preventDefault();
              void save();
            }}
          >
            <Field label="Reading" labelHidden type="number" value={draft} onValueChange={setDraft} autoFocus wide={false} />
            <Button type="submit" variant="primary" busy={adding}>
              Save
            </Button>
          </form>
        )}
        {d.readings.map((r) => (
          <div key={r.id} className="went">
            <From r={r} when={fmtDate(r.period_end)} />
            <span className="row-fig">{amount(r.value, k.unit)}</span>
          </div>
        ))}
      </section>
    </SidePanel>
  );
}

/** The readings over time with the target as a dashed line. */
function KpiChart({ d }: { d: KpiDetail }) {
  const rs = [...d.readings].reverse();
  if (rs.length < 2) return null;
  const target = d.links[0]?.target ?? null;
  const short = (r: (typeof rs)[number] | undefined) => (r ? fmtDate(r.period_end) : undefined);
  return (
    <div className="pnl-chart">
      <LineChart
        points={rs.map((r) => r.value)}
        target={target}
        fmt={(v) => amount(v, d.kpi.unit)}
        from={short(rs[0])}
        to={short(rs.at(-1))}
        label={target != null ? `${d.kpi.name} over time, against ${amount(target, d.kpi.unit)}` : `${d.kpi.name} over time`}
      />
    </div>
  );
}

const UNITS = [
  { value: 'none', label: 'Number' },
  { value: '$', label: 'Dollars' },
  { value: '%', label: 'Percent' },
];
const DIRECTIONS = [
  { value: 'up', label: 'At least' },
  { value: 'down', label: 'At most' },
];
const ymd = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

function KpiEdit({ kid }: { kid: string }) {
  const q = useQuery(kpiQuery(kid));
  if (!q.data) return null;
  return <KpiForm kpi={q.data} />;
}

/** Add a KPI, or change one (`kpi`): name, unit, who reads it; with a goal, its target, direction and by when (they live
    on that goal's link to the KPI). The form stays open, saying so, until every change is taken. */
function KpiForm({ kpi, goal = null }: { kpi?: KpiDetail; goal?: string | null }) {
  const k = kpi?.kpi;
  const link = kpi?.links[0];
  const actors = useIdentities()?.actors ?? [];
  const goals = useQuery(goalsTreeQuery).data?.goals ?? [];
  const press = usePress();
  const [name, setName] = useState(k?.name ?? '');
  const [goalId, setGoalId] = useState<string | null>(link?.goal_id ?? goal);
  const [unit, setUnit] = useState(k?.unit || 'none');
  const [direction, setDirection] = useState<'up' | 'down'>(k?.direction === 'down' ? 'down' : 'up');
  const [target, setTarget] = useState(link?.target != null ? String(link.target) : '');
  const [deadline, setDeadline] = useState<Date | null>(link?.deadline ? new Date(`${link.deadline}T12:00:00`) : null);
  const [owner, setOwner] = useState<string | null>(k?.owner_id || null);
  const [bad, setBad] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const save = async () => {
    const t = target.trim() === '' ? null : Number(target);
    if (!name.trim() || (t != null && !Number.isFinite(t))) return setBad(true);
    setBusy(true);
    setFailed(false);
    try {
      const fields = { goal: goalId, name: name.trim(), unit: unit === 'none' ? '' : unit, direction, target: goalId ? t : null, deadline: goalId && deadline ? ymd(deadline) : null, owner };
      setFailed(!(await (k ? press('kpis.update', { kpi: k.id, ...fields }) : press('kpis.create', fields))));
    } finally {
      setBusy(false);
    }
  };
  const live = goals.filter((g) => !g.id.startsWith('tmp:') && g.status !== 'done' && g.status !== 'dropped');
  return (
    <SidePanel
      title={k ? 'Edit KPI' : 'Add KPI'}
      target="panel:kpi-form"
      className="kpi-pnl"
      onClose={() => void press('growth.closePanel', {})}
      foot={
        <>
          {failed && (
            <p className="kf-err" role="alert">
              Couldn't save
            </p>
          )}
          <Button variant="primary" busy={busy} onClick={() => save()}>
            Save
          </Button>
          <Button variant="quiet" onClick={() => void (k ? press('kpis.open', { kpi: k.id }) : press('growth.closePanel', {}))}>
            Cancel
          </Button>
        </>
      }
    >
      <form
        className="rail-sec kf"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <span className="kf-l">Name</span>
        <div className="kf-c">
          <Field label="Name" labelHidden value={name} onValueChange={setName} autoFocus error={bad && !name.trim() ? 'Name it' : undefined} />
        </div>
        <span className="kf-l">Goal</span>
        <div className="kf-c">
          <Select label="Goal" labelHidden placeholder="None" options={live.map((g) => ({ value: g.id, label: g.title }))} value={goalId} onValueChange={setGoalId} />
        </div>
        <span className="kf-l">Unit</span>
        <div className="kf-c">
          <Select label="Unit" labelHidden options={UNITS.some((u) => u.value === unit) ? UNITS : [...UNITS, { value: unit, label: unit }]} value={unit} onValueChange={setUnit} />
        </div>
        {goalId && (
          <>
            <span className="kf-l">Target</span>
            <div className="kf-c">
              <Select label="Direction" labelHidden options={DIRECTIONS} value={direction} onValueChange={(v) => setDirection(v === 'down' ? 'down' : 'up')} />
              <span className="kf-num">
                <Field label="Target" labelHidden type="number" value={target} onValueChange={setTarget} wide={false} />
              </span>
            </div>
            <span className="kf-l">By</span>
            <div className="kf-c">
              <DatePick label="By" labelHidden withTime={false} value={deadline} onValueChange={setDeadline} />
            </div>
          </>
        )}
        <span className="kf-l">Reads it</span>
        <div className="kf-c">
          <Select
            label="Reads it"
            labelHidden
            options={actors.map((a) => ({ value: a.id, label: a.name, meta: a.kind === 'agent' ? 'Agent' : undefined }))}
            value={owner}
            onValueChange={setOwner}
          />
        </div>
      </form>
    </SidePanel>
  );
}

const ROLES: { value: GrowthRole | ''; label: string }[] = [
  { value: '', label: 'None' },
  { value: 'north_star', label: 'North Star' },
  { value: 'input', label: 'Input' },
  { value: 'guardrail', label: 'Guardrail' },
  { value: 'check_signups', label: 'Check: sign-ups' },
  { value: 'check_new_customers', label: 'Check: new customers' },
  { value: 'check_cost', label: 'Check: cost' },
];

/** The KPIs under `kid` in the KPI tree, and itself: what it may not feed. */
export function below(kpis: readonly PlacedKpi[], kid: string): Set<string> {
  const out = new Set([kid]);
  for (let grew = true; grew; ) {
    grew = false;
    for (const k of kpis)
      if (k.parent_kpi_id && out.has(k.parent_kpi_id) && !out.has(k.id)) {
        out.add(k.id);
        grew = true;
      }
  }
  return out;
}

/** A KPI's place in the KPI tree: what it feeds (never itself or anything under it) and its role. */
function KpiPlace({ kid }: { kid: string }) {
  const q = useQuery(placedKpisQuery);
  const press = usePress();
  const kpis = q.data ?? [];
  const k = kpis.find((x) => x.id === kid);
  const [feeds, setFeeds] = useState<string | null>(null);
  const [role, setRole] = useState<GrowthRole | '' | null>(null);
  const [busy, setBusy] = useState(false);
  const shownFeeds = feeds ?? k?.parent_kpi_id ?? '';
  const shownRole = role ?? k?.growth_role ?? '';
  const out = below(kpis, kid);
  const save = async () => {
    setBusy(true);
    try {
      await press('kpis.place', { kpi: kid, feeds: shownFeeds || null, role: shownRole || null });
    } finally {
      setBusy(false);
    }
  };
  return (
    <SidePanel
      title={k?.name ?? 'Place KPI'}
      target="panel:kpi-place"
      className="kpi-pnl"
      onClose={() => void press('growth.closePanel', {})}
      foot={
        k && (
          <>
            <Button variant="primary" busy={busy} onClick={() => save()}>
              Save
            </Button>
            <Button variant="quiet" onClick={() => void press('kpis.open', { kpi: kid })}>
              Cancel
            </Button>
          </>
        )
      }
    >
      {q.isPending && <p className="rail-sec pt-none">Loading</p>}
      {q.isError && (
        <p className="rail-sec pt-none">
          <ReadFault what="The KPI tree" reads={[q]} inline />
        </p>
      )}
      {q.data && !k && <p className="rail-sec pt-none">Not in the KPI tree</p>}
      {k && (
        <div className="rail-sec kf">
          <span className="kf-l">Feeds</span>
          <div className="kf-c">
            <Select label="Feeds" labelHidden options={[{ value: '', label: 'None' }, ...kpis.filter((x) => !out.has(x.id)).map((x) => ({ value: x.id, label: x.name }))]} value={shownFeeds} onValueChange={setFeeds} />
          </div>
          <span className="kf-l">Role</span>
          <div className="kf-c">
            <Select label="Role" labelHidden options={ROLES} value={shownRole} onValueChange={setRole} />
          </div>
        </div>
      )}
    </SidePanel>
  );
}
