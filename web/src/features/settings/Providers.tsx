import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { Fragment, useId, useState } from 'react';
import { reasonIn, run } from '@/actions';
import type { PlanExit } from '@/api/schema';
import { meQuery } from '@/data';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { IconButton } from '@/kit/IconButton';
import { Facts } from '@/kit/LabelValue';
import { Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { SectionHead } from '@/kit/SectionHead';
import { Select } from '@/kit/Select';
import { fmtDate } from '@/lib';
import { faultHides, ReadFault, Section } from '@/pagekinds';
import { editSubscriptionName, maxLiveTurns } from './actions';
import { ConnectPlan } from './ConnectPlan';
import { GatewayLines } from './Gateway';
import { Line, Meter, act, agentsWord, usd, useAdmin } from './parts';
import { limitReset, atUsageLimit, needsReconnect, providerBadge } from './providerStatus';
import { accessQuery, gatewayQuery, planExitQuery, providersQuery, SIGN_IN_KINDS, subscriptionsQuery, type SignInKind, type Subscription } from './queries';

const isPlan = (kind: string): kind is SignInKind => (SIGN_IN_KINDS as readonly string[]).includes(kind);
const DEFAULT_PLAN_NAME = /^(?:.+?'s )?(?:Claude|ChatGPT|Antigravity) plan(?: \d+)?$/i;

function providerGroupLabel(s: Subscription) {
  if (s.runtime === 'claude') return 'Claude';
  if (s.runtime === 'codex') return 'ChatGPT';
  return s.label.replace(/ plan$/i, '');
}

function planDisplay(s: Subscription, pooled: boolean) {
  const plan = isPlan(s.kind);
  const email = plan && s.preview && s.preview.includes('@') ? s.preview : '';
  const primary = email || s.name;
  const customName = email && s.name && s.name !== email && !DEFAULT_PLAN_NAME.test(s.name.trim()) ? s.name : '';
  const tokenPreview = !email ? s.preview : '';
  const by = !pooled && plan ? (s.owner_id ? s.owner_name || 'A teammate' : `Added by ${s.added_by_name || 'A teammate'}`) : '';
  return { primary, customName, tokenPreview, by };
}

type Owner = { id: string; name: string };
type Adding = ({ sign: SignInKind } | { key: string; label: string }) & { owner?: Owner };
type Change = 'reconnect' | 'replace' | 'rename' | 'limit' | 'remove';

function KeyDialog({ kind, label, subscription, owner, onClose }: { kind: string; label: string; subscription?: Subscription; owner?: Owner; onClose: () => void }) {
  const [secret, setSecret] = useState('');
  const [company, setCompany] = useState(false);
  const mayShare = useAdmin() && !subscription && !owner;
  const [restart, setRestart] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const save = async (confirm = false) => {
    setBusy(true);
    try {
      if (!subscription) {
        if (await act('settings.addKey', { kind, secret: secret.trim(), ...(owner && { owner: owner.id }), ...(mayShare && company && { company: true }) })) onClose();
        return;
      }
      const result = await run('settings.pastePlan', { subscription: subscription.id, secret: secret.trim(), ...(confirm && { confirm: true }) }, { via: 'click' });
      if (result.ok) return onClose();
      if (result.error === 'confirm_restart' && !confirm) {
        setRestart(reasonIn(result) ?? 'Running work will restart');
      } else {
        setRestart(null);
        setError(reasonIn(result) ?? "Couldn't replace the key");
      }
    } finally {
      setBusy(false);
    }
  };
  const verb = subscription ? 'Replace key' : 'Add';
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && !busy && onClose()}
      title={restart ? 'Restart runs?' : subscription ? `Replace key for ${subscription.name}` : `Add ${label}${owner ? ` for ${owner.name}` : ''}`}
      alert={!!restart}
      description={restart ?? error ?? undefined}
      actions={
        <>
          <Button disabled={busy} onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={secret.trim().length < 8} onClick={() => save(!!restart)}>{verb}</Button>
        </>
      }
    >
      {!restart && <Field label={label} type="password" value={secret} onValueChange={setSecret} disabled={busy} autoComplete="off" autoFocus />}
      {mayShare && <Checkbox label="Company key (shared with team and Decide)" checked={company} onCheckedChange={setCompany} disabled={busy} />}
    </Dialog>
  );
}

/** Tico's own OpenRouter key: pasted once here, given to other agents in Library › Apps. */
function OpenRouterDialog({ connected, onClose }: { connected: boolean; onClose: () => void }) {
  // As it was when opened: the words hold still while the save lands.
  const [replacing] = useState(connected);
  const [secret, setSecret] = useState('');
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    try {
      if (await act('settings.saveOpenRouter', { secret: secret.trim() })) onClose();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && !busy && onClose()}
      title={replacing ? 'Change OpenRouter key' : 'Add OpenRouter API key'}
      description={replacing ? 'Every agent that uses the old key gets the new one.' : 'Tico uses this key. You can give it to other agents in Library › Apps.'}
      actions={
        <>
          <Button disabled={busy} onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={secret.trim().length < 8} onClick={save}>{replacing ? 'Change' : 'Add'}</Button>
        </>
      }
    >
      <Field label="OpenRouter API key" type="password" value={secret} onValueChange={setSecret} disabled={busy} autoComplete="off" autoFocus />
    </Dialog>
  );
}

function OpenRouter({ admin, onChange }: { admin: boolean; onChange: () => void }) {
  const [removing, setRemoving] = useState(false);
  const [busy, setBusy] = useState(false);
  const close = () => setRemoving(false);
  const remove = async () => {
    setBusy(true);
    try {
      if (await act('settings.removeOpenRouter', {})) close();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Section name="OpenRouter" target="setting:openrouter">
      <Facts label="OpenRouter">
        <Line label="API key">
          Saved
          {admin && <> <button type="button" className="verb" onClick={onChange}>Change</button> <button type="button" className="verb" onClick={() => setRemoving(true)}>Remove</button></>}
        </Line>
        <Line label="Used by">Tico. Give it to other agents in <Link className="verb" to="/library/tools">Library › Apps</Link></Line>
      </Facts>
      <Dialog
        open={removing}
        onOpenChange={(o) => !o && !busy && close()}
        alert
        title="Remove OpenRouter key?"
        description="Tico and every other agent that uses this key lose it."
        actions={
          <>
            <Button disabled={busy} onClick={close}>Cancel</Button>
            <Button variant="primary" busy={busy} onClick={remove}>Remove</Button>
          </>
        }
      />
    </Section>
  );
}

function RenameDialog({ s, title, onClose }: { s: Subscription; title: string; onClose: () => void }) {
  const [name, setName] = useState(s.name);
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    try {
      if (await act('settings.editSubscription', { subscription: s.id, name })) onClose();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && !busy && onClose()}
      title={`Rename ${title}`}
      actions={
        <>
          <Button disabled={busy} onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!editSubscriptionName.safeParse(name).success} onClick={save}>Save</Button>
        </>
      }
    >
      <Field label="Name" value={name} onValueChange={setName} disabled={busy} autoFocus />
    </Dialog>
  );
}

function MaxLiveTurnsDialog({ s, title, onClose }: { s: Subscription; title: string; onClose: () => void }) {
  const current = s.max_live_turns ?? 20;
  const [value, setValue] = useState(String(current));
  const [busy, setBusy] = useState(false);
  const trimmed = value.trim();
  const parsed = maxLiveTurns.safeParse(trimmed === '' ? NaN : Number(trimmed));
  const save = async () => {
    if (busy || !parsed.success || parsed.data === current) return;
    setBusy(true);
    try {
      if (await act('settings.editSubscription', { subscription: s.id, max_live_turns: parsed.data })) onClose();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && !busy && onClose()}
      title="Max live turns"
      description={title}
      actions={
        <>
          <Button disabled={busy} onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!parsed.success || parsed.data === current} onClick={save}>Save</Button>
        </>
      }
    >
      <Field
        label="Max live turns"
        type="number"
        value={value}
        onValueChange={setValue}
        disabled={busy}
        error={parsed.success ? undefined : '1 to 200'}
        autoFocus
      />
    </Dialog>
  );
}

type ResetCredits = NonNullable<NonNullable<Subscription['usage']>['reset_credits']>;
const RESET_KINDS: Record<ResetCredits['options'][number]['kind'], string> = {
  session: '5-hour',
  weekly: 'weekly',
  fable: 'Fable',
  full: 'full',
};

/** "5-hour reset, 2 weekly resets (next expires Mar 4)": each kind of reset a Claude plan can use now, with when the
 * soonest of them expires, from its last usage read. */
function resetCreditsText(credits: ResetCredits) {
  return credits.options
    .map(({ kind, count, expires_at }) => {
      const what = count === 1 ? `${RESET_KINDS[kind]} reset` : `${count} ${RESET_KINDS[kind]} resets`;
      const ends = expires_at && fmtDate(expires_at);
      return ends ? `${what} (${count === 1 ? 'expires' : 'next expires'} ${ends})` : what;
    })
    .join(', ');
}

type ModelWeek = NonNullable<NonNullable<Subscription['usage']>['models']>[number];

function modelWeeksText(models: readonly ModelWeek[]) {
  return models
    .map(({ model, used_percent, resets_at }) => {
      const pct = used_percent == null ? '' : ` ${Number(used_percent.toFixed(1))}%`;
      return `${model}${pct}${resets_at ? ` (resets ${fmtDate(resets_at)})` : ''}`;
    })
    .join(', ');
}

function creditsWord(count: number | undefined) {
  return count ? ` · ${count} reset credit${count === 1 ? '' : 's'}` : '';
}

function Usage({ s, canRefresh }: { s: Subscription; canRefresh: boolean }) {
  const [refreshing, setRefreshing] = useState(false);
  const u = s.usage;
  const credits = u?.reset_credits?.available;
  const pending = refreshing || s.usage_refresh?.state === 'requested';
  const refresh = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      await act('settings.refreshUsage', { subscription: s.id });
    } finally {
      setRefreshing(false);
    }
  };
  if (u?.used_pct != null) {
    const reset = limitReset(s);
    return (
      <span className="provider-usage">
        <Meter pct={u.used_pct} over={atUsageLimit(s)} />
        <span className="provider-usage-meta">
          <small>
            {Number(u.used_pct.toFixed(1))}%{u.window ? ` of ${u.window === 'week' ? 'week' : '5 hours'}` : ''}{reset && `, resets ${reset}`}
            {creditsWord(credits)}
          </small>
          {canRefresh && (
            <button type="button" className="verb is-quiet" disabled={pending} onClick={() => void refresh()}>
              {pending ? 'Checking…' : 'Refresh'}
            </button>
          )}
        </span>
      </span>
    );
  }
  return (
    <span className="provider-usage provider-usage-missing">
      <span>{u?.cost_usd_month != null ? `${usd(u.cost_usd_month)} this month` : u?.reason || '—'}{creditsWord(credits)}</span>
      {canRefresh && (
        <button type="button" className="verb is-quiet" disabled={pending} onClick={() => void refresh()}>
          {pending ? 'Checking…' : 'Refresh'}
        </button>
      )}
    </span>
  );
}

function ProviderRow({
  s,
  admin,
  own,
  open,
  pooled,
  grouped,
}: {
  s: Subscription;
  admin: boolean;
  own: boolean;
  open: boolean;
  pooled: boolean;
  grouped: boolean;
}) {
  const [changing, setChanging] = useState<Change | null>(null);
  const plan = isPlan(s.kind);
  const agents = s.agents ?? [];
  const badge = providerBadge(s);
  const atLimit = atUsageLimit(s) || !!s.usage?.quota_hold_until;
  const credits = s.usage?.reset_credits;
  const modelWeeks = s.usage?.models ?? [];
  const expandable =
    !!badge.detail || agents.length > 0 || (plan && s.max_live_turns !== undefined) || !!credits?.options.length || modelWeeks.length > 0;
  const { primary, customName, tokenPreview, by } = planDisplay(s, pooled);
  const byWhen = s.reconnect_by && !needsReconnect(s) && fmtDate(s.reconnect_by);
  const manage = admin || own;
  const mayRemove = s.can_remove ?? manage;
  const canRefreshUsage =
    manage && (s.runtime === 'claude' || s.runtime === 'antigravity') && plan && !needsReconnect(s);
  const showKind = !grouped;
  const showAgents = !pooled;
  const rowClass = ['row', 'g-provider', showKind && 'has-kind', showAgents && 'has-agents', atLimit && 'is-off'].filter(Boolean).join(' ');
  const close = () => setChanging(null);
  return (
    <>
      <div className={rowClass} data-target={`subscription:${s.id}`} title={primary}>
        <div className="provider-name">
          {expandable ? <Link
            className="row-title"
            to="/settings/$section"
            params={{ section: 'providers' }}
            search={open ? {} : { open: s.id }}
            aria-expanded={open}
          >
            {primary}
          </Link> : <span className="row-title">{primary}</span>}
          {customName && <small title={customName}>{customName}</small>}
          {by && <small title={by}>{by}</small>}
          {tokenPreview && <small title={tokenPreview}>{tokenPreview}</small>}
          {byWhen && <small>Reconnect by {byWhen}</small>}
        </div>
        {showKind && (
          <div className="provider-kind">
            {plan ? s.label : 'API key'}
          </div>
        )}
        {!needsReconnect(s) && !s.problem ? (
          <Usage s={s} canRefresh={canRefreshUsage} />
        ) : (
          <span className="provider-usage" />
        )}
        <span className="provider-badge">
          <Pill flag={badge.label === 'Problem' || needsReconnect(s) || atLimit} title={badge.detail}>
            {badge.label}
          </Pill>
        </span>
        {showAgents && <span className="provider-agents">Picked by {agentsWord(agents.length)}</span>}
        <span className="provider-more">
          {(manage || mayRemove) && (
            <Menu trigger={<IconButton icon="more" label={`More for ${primary}`} size="sm" quiet />}>
              {manage && <MenuItem label={plan ? 'Reconnect' : 'Replace key'} onSelect={() => setChanging(plan ? 'reconnect' : 'replace')} />}
              {manage && plan && s.usage?.quota_hold_until && (
                <MenuItem label="Try now" onSelect={() => void act('settings.tryPlanNow', { subscription: s.id })} />
              )}
              {canRefreshUsage && (
                <MenuItem label="Refresh usage" onSelect={() => void act('settings.refreshUsage', { subscription: s.id })} />
              )}
              {manage && plan && s.max_live_turns !== undefined && (
                <MenuItem label="Max live turns" meta={String(s.max_live_turns)} onSelect={() => setChanging('limit')} />
              )}
              {manage && <MenuItem label="Rename" onSelect={() => setChanging('rename')} />}
              {mayRemove && <MenuItem label="Remove" onSelect={() => setChanging('remove')} />}
            </Menu>
          )}
        </span>
      </div>
      {open && expandable && (
        <Facts label={primary}>
          {badge.detail && <Line label="State">{badge.detail}</Line>}
          {plan && s.max_live_turns !== undefined && <Line label="Max live turns">{s.max_live_turns}</Line>}
          {!!credits?.options.length && <Line label="Reset credits">{resetCreditsText(credits)}</Line>}
          {modelWeeks.length > 0 && <Line label="Model weeks">{modelWeeksText(modelWeeks)}</Line>}
          {agents.length > 0 && (
            <Line label="Picked by">
              {/* one run of words: each name a flex item of its own would be a column, and run off the page */}
              <span>
                {agents.map((a, i) => (
                  <Fragment key={a.id}>
                    {i > 0 && ', '}
                    {a.name}
                    {a.fallback && <> <Pill>Fallback</Pill></>}
                  </Fragment>
                ))}
              </span>
            </Line>
          )}
        </Facts>
      )}
      {changing === 'reconnect' && manage && isPlan(s.kind) && <ConnectPlan kind={s.kind} subscription={s.id} onClose={close} />}
      {changing === 'replace' && manage && <KeyDialog kind={s.kind} label="API key" subscription={s} onClose={close} />}
      {changing === 'limit' && manage && plan && s.max_live_turns !== undefined && <MaxLiveTurnsDialog s={s} title={primary} onClose={close} />}
      {changing === 'rename' && manage && <RenameDialog s={s} title={primary} onClose={close} />}
      <Dialog
        open={changing === 'remove' && mayRemove}
        onOpenChange={(o) => !o && close()}
        alert
        title={`Remove ${primary}?`}
        description={s.removal_agents === undefined ? undefined : `${agentsWord(s.removal_agents)} will lose Paid by.`}
        actions={
          <>
            <Button onClick={close}>Cancel</Button>
            <Button variant="primary" onClick={async () => { if (await act('settings.removeSubscription', { subscription: s.id })) close(); }}>Remove</Button>
          </>
        }
      />
    </>
  );
}

function ExitPicker({ exit, close }: { exit: PlanExit; close: () => void }) {
  const read = useInfiniteQuery(planExitQuery(exit.person_id));
  const { isPending, hasNextPage, isFetchingNextPage, fetchNextPage } = read;
  // a refusal hides the computers read before too (faultHides)
  const data = faultHides(read) ? undefined : read.data;
  const [computer, choose] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const options = data?.pages.flatMap((page) => page.computers.map(({ id, label }) => ({ value: id, label }))) ?? [];
  const save = async () => {
    if (!computer) return;
    setBusy(true);
    try {
      if (await act('settings.changePlanExit', { person: exit.person_id, computer })) close();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && !busy && close()}
      title="Change exit computer"
      actions={
        <>
          <Button disabled={busy} onClick={close}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!computer || computer === exit.runner_id} onClick={save}>Save</Button>
        </>
      }
    >
      {faultHides(read) ? <ReadFault what="Computers" reads={[read]} inline /> : (
        <Select label="Computer" value={computer ?? exit.runner_id} options={options} onValueChange={choose}
          placeholder={isPending ? 'Loading…' : options.length ? 'Choose a computer' : 'No computers'} disabled={busy || options.length === 0} />
      )}
      {hasNextPage && data && <Button variant="quiet" busy={isFetchingNextPage} onClick={() => void fetchNextPage()}>More computers</Button>}
    </Dialog>
  );
}

function Pool({
  name,
  list,
  admin,
  own = false,
  pooled = false,
  open,
  exit,
  defaultExpanded = true,
}: {
  name: string;
  list: Subscription[];
  admin: boolean;
  own?: boolean;
  pooled?: boolean;
  open?: string;
  exit?: PlanExit;
  defaultExpanded?: boolean;
}) {
  const content = useId();
  const [changingExit, setChangingExit] = useState(false);
  const opened = open?.replace(/^subscription:/, '');
  const addressed = list.some((s) => s.id === opened) ? opened : undefined;
  const [toggle, setToggle] = useState<{ addressed?: string; expanded: boolean }>();
  const expanded = toggle && toggle.addressed === addressed ? toggle.expanded : defaultExpanded || !!addressed;
  const plans = list.filter((s) => isPlan(s.kind));
  const keys = list.filter((s) => !isPlan(s.kind));
  const agents = new Set(list.flatMap((s) => (s.agents ?? []).map((a) => a.id)));
  const summary = [
    plans.length && `${plans.length} ${plans.length === 1 ? 'plan' : 'plans'}`,
    keys.length && `${keys.length} ${keys.length === 1 ? 'key' : 'keys'}`,
  ].filter(Boolean).join(', ') || 'empty';
  const sorted = [...plans].sort((a, b) => a.runtime.localeCompare(b.runtime) || (a.order ?? Infinity) - (b.order ?? Infinity));
  const planGroups: { label: string; items: Subscription[] }[] = [];
  for (const s of sorted) {
    const label = providerGroupLabel(s);
    const prev = planGroups.at(-1);
    if (prev && prev.label === label) prev.items.push(s);
    else planGroups.push({ label, items: [s] });
  }
  return (
    <section className="provider-pool" aria-label={name}>
      <header className="provider-pool-head">
        <SectionHead level={2} name={name} open={expanded} controls={content} onToggle={() => setToggle({ addressed, expanded: !expanded })} />
        <span>{summary}</span>
        {exit && list.some((s) => isPlan(s.kind)) && (
          <span>
            Exit: {exit.runner_label ?? 'None'}
            {exit.can_change && <> <button type="button" className="verb" onClick={() => setChangingExit(true)}>Change</button></>}
          </span>
        )}
        {list.length > 0 && <span className="provider-pool-count">Picked by {agentsWord(agents.size)}</span>}
      </header>
      {changingExit && exit?.can_change && <ExitPicker exit={exit} close={() => setChangingExit(false)} />}
      <div id={content} hidden={!expanded}>
        {expanded && (
          <>
            {planGroups.map((group) => (
              <div key={group.label} className="provider-group">
                <h4 className="provider-group-head">{group.label}</h4>
                {group.items.map((s) => (
                  <ProviderRow key={s.id} s={s} admin={admin} own={own} open={addressed === s.id} pooled={pooled} grouped />
                ))}
              </div>
            ))}
            {keys.length > 0 && (planGroups.length > 0 ? (
              <div className="provider-group">
                <h4 className="provider-group-head">API keys</h4>
                {keys.map((s) => (
                  <ProviderRow key={s.id} s={s} admin={admin} own={own} open={addressed === s.id} pooled={pooled} grouped />
                ))}
              </div>
            ) : keys.map((s) => (
              <ProviderRow key={s.id} s={s} admin={admin} own={own} open={addressed === s.id} pooled={pooled} grouped={false} />
            )))}
          </>
        )}
      </div>
    </section>
  );
}

export function Providers({ open }: { open?: string }) {
  const { data } = useQuery(subscriptionsQuery);
  const { data: me } = useQuery(meQuery);
  const providers = useQuery(providersQuery).data;
  const decide = providers?.decide;
  const openRouter = !!providers?.openrouter_connected;
  const { data: gateway } = useQuery({ ...gatewayQuery, retry: false });
  const admin = useAdmin();
  const { data: access } = useQuery({ ...accessQuery, retry: false, enabled: admin });
  const [adding, setAdding] = useState<Adding | null>(null);
  const [pasting, setPasting] = useState(false);
  if (!data) return null;
  const exits = new Map(data.plan_exits?.map((exit) => [`human:${exit.person_id}`, exit]));
  const mine: Subscription[] = [];
  const ownerless: Subscription[] = [];
  const company: Subscription[] = [];
  const other = new Map<string, { name: string; list: Subscription[] }>();
  for (const s of data.subscriptions) {
    if (!s.owner_id) (isPlan(s.kind) ? ownerless : company).push(s);
    else if (s.owner_id === me?.id) mine.push(s);
    else {
      const pool = other.get(s.owner_id);
      if (pool) pool.list.push(s);
      else other.set(s.owner_id, { name: s.owner_name || 'A teammate', list: [s] });
    }
  }
  const signIns = data.kinds.filter((k): k is typeof k & { kind: SignInKind } => k.connect && isPlan(k.kind));
  const keys = data.kinds.filter((k) => !k.connect);
  const addKinds = (owner?: Owner) => (
    <>
      {signIns.map((k) => <MenuItem key={k.kind} label={k.label} meta="Sign in" onSelect={() => setAdding({ sign: k.kind, owner })} />)}
      {signIns.length > 0 && keys.length > 0 && <MenuRule />}
      {keys.map((k) => <MenuItem key={k.kind} label={k.label.replace(/ API key$/, ' key')} meta="Paste" onSelect={() => setAdding({ key: k.kind, label: k.secret_label || k.label, owner })} />)}
    </>
  );
  const people = admin ? (access?.people ?? []).filter((p) => !p.left && p.sign_in && `human:${p.id}` !== me?.id) : [];
  const add = (
    <Menu trigger={<Button icon="plus" variant="primary">Add</Button>}>
      {addKinds()}
      {admin && providers && !openRouter && <MenuItem label="OpenRouter key" meta="Paste" onSelect={() => setPasting(true)} />}
      {people.length > 0 && (
        <>
          <MenuRule />
          <MenuSub label="Add for a teammate">
            {people.map((p) => <MenuSub key={p.id} label={p.name}>{addKinds(p)}</MenuSub>)}
          </MenuSub>
        </>
      )}
    </Menu>
  );
  return (
    <>
      <div className="stage provider-pools" data-target="setting:subscriptions">
        <SectionHead name="Providers" actions={add} />
        <Pool name="Your pool" list={mine} admin={admin} own pooled open={open} exit={exits.get(me?.id ?? '')} />
        {[...other].sort(([, a], [, b]) => a.name.localeCompare(b.name)).map(([id, pool]) => (
          <Pool key={id} name={`${pool.name}'s pool`} list={pool.list} admin={admin} pooled open={open} exit={exits.get(id)} defaultExpanded={false} />
        ))}
        {ownerless.length > 0 && <Pool name="No owner" list={ownerless} admin={admin} open={open} />}
        {company.length > 0 && <Pool name="Company keys" list={company} admin={admin} open={open} />}
      </div>
      {openRouter && <OpenRouter admin={admin} onChange={() => setPasting(true)} />}
      {decide && (
        <Section name="Decide" target="setting:decide">
          <Facts label="Decide">
            <Line label="Runs on">{decide.label}</Line>
          </Facts>
        </Section>
      )}
      {gateway && (gateway.connected || (me?.role === 'owner' && gateway.editable)) && (
        <Section name="Agent Tools" target="setting:fallback">
          <Facts label="Agent Tools">
            <GatewayLines />
            {gateway.connected && <Line label="Agent Tools limit"><Link className="verb" to="/permissions" search={{ tab: 'caps' }}>Access & Budgets</Link></Line>}
          </Facts>
        </Section>
      )}
      {pasting && <OpenRouterDialog connected={openRouter} onClose={() => setPasting(false)} />}
      {adding && 'sign' in adding && <ConnectPlan kind={adding.sign} owner={adding.owner} onClose={() => setAdding(null)} />}
      {adding && 'key' in adding && <KeyDialog kind={adding.key} label={adding.label} owner={adding.owner} onClose={() => setAdding(null)} />}
    </>
  );
}
