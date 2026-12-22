import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusal } from '@/actions';
import { run } from '@/actions/run';
import { useDirectory, type Directory } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Link } from '@/kit/Link';
import { Select } from '@/kit/Select';
import { SkeletonRows } from '@/kit/Skeleton';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { fmtMoney } from '@/lib';
import { ReadFault, Section } from '@/pagekinds';
import { LimitDrawer, type DrawerEdit } from './LimitDrawer';
import {
  limitsCatalogQuery,
  releaseRunaway,
  resumeCompanyPause,
  saveLimit,
  type LimitActiveItem,
  type LimitOrigin,
  type LimitsSearch,
} from './queries';
import './limits.css';

const peopleOf = (d: Directory) =>
  d.actors.filter((a) => a.kind === 'person').map((a) => ({ actor: a.id, name: a.name }));
const NO_PEOPLE: { actor: string; name: string }[] = [];

function originTag(origin: LimitOrigin, show: boolean) {
  if (!show) return null;
  const label = origin === 'own' ? 'own' : origin === 'team' ? 'from Team' : 'from Company';
  // a space, not a margin: where the chip starts a line of its own it stands on the title's edge
  return (
    <>
      {' '}
      <span className="lim-origin">{label}</span>
    </>
  );
}

/** Budgets: spend caps, pace limits, the runaway guard and the holds on now, for the company, a team or an
    agent. Drawn inside Access & Budgets (`/permissions?tab=caps`); `onSearch` moves its scope and deep links in the
    address that hosts it. */
export function LimitsBody({ search, onSearch }: { search: LimitsSearch; onSearch: (next: LimitsSearch) => void }) {
  const scope = search.scope;
  // the last scope's answer keeps the list of scopes while the next one is read, never its budgets
  const q = useQuery({ ...limitsCatalogQuery(scope), placeholderData: keepPreviousData });
  const data = q.isPlaceholderData ? undefined : q.data;
  const scopes = q.data?.scopes;
  const people = useDirectory(peopleOf) ?? NO_PEOPLE;
  const [editing, setEditing] = useState<DrawerEdit | null>(null);
  const [dismissedLink, setDismissedLink] = useState<string>('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [clearingQueue, setClearingQueue] = useState(false);
  const [queueScope, setQueueScope] = useState('company');

  const linkKey = search.period || search.edit ? `${scope ?? 'company'}|${search.edit ?? ''}|${search.period ?? ''}` : '';
  const deepLinkEdit: DrawerEdit | null = (() => {
    if (!data || !linkKey || dismissedLink === linkKey) return null;
    const match =
      (search.edit ? data.money.rows.find((r) => r.target === search.edit && r.can_edit) : undefined) ??
      (data.scope.kind === 'bot'
        ? data.money.rows.find((r) => r.target === 'ai_agent' && r.can_edit)
        : data.scope.kind === 'team'
          ? data.money.rows.find((r) => r.target === 'ai_team_pool' && r.can_edit)
          : data.money.rows.find((r) => (r.target === 'ai_default' || r.target === 'ai_company_pool') && r.can_edit));
    return match ? { kind: 'money', row: match, initialPeriod: search.period } : null;
  })();
  const activeEdit = editing ?? deepLinkEdit;

  const doReleaseRunaway = async (botSlug: string, label: string, busyKey: string, holdId?: string | null) => {
    setBusyId(busyKey);
    try {
      const res = await releaseRunaway(botSlug, scope, holdId);
      toast(
        res.released
          ? { text: `Released ${label}`, kind: 'done' }
          : { text: `${label} hold was already cleared or replaced` },
      );
    } catch (err) {
      toast({ text: err instanceof Error && err.message ? err.message : 'Could not release', kind: 'failed' });
    } finally {
      setBusyId(null);
    }
  };

  const scopeOptions = [
    { value: 'company', label: 'Company' },
    ...(scopes?.teams.map((t) => ({ value: `team:${t.id}`, label: `Team: ${t.name}` })) ?? []),
    ...(scopes?.agents.map((a) => ({
      value: `bot:${a.slug}`,
      label: a.own_count > 0 ? `${a.name} (${a.own_count} own)` : a.name,
    })) ?? []),
  ];

  const onScopeChange = (next: string) => onSearch(next === 'company' ? {} : { scope: next });

  const onActiveAction = async (item: LimitActiveItem) => {
    if (!data) return;
    if (item.action_kind === 'release_runaway' && item.scope_id) {
      await doReleaseRunaway(item.scope_id, item.subject_name, item.id, item.hold_id);
      return;
    }
    if (item.action_kind === 'resume_company') {
      setBusyId(item.id);
      try {
        await resumeCompanyPause();
        toast({ text: 'Resumed company', kind: 'done' });
      } catch (err) {
        toast({ text: err instanceof Error ? err.message : 'Could not resume', kind: 'failed' });
      } finally {
        setBusyId(null);
      }
      return;
    }
    if (item.action_kind === 'raise' && item.target) {
      const match = data.money.rows.find(
        (r) => r.target === item.target && (!item.scope_id || r.scope_id === item.scope_id),
      );
      if (match) {
        setEditing({ kind: 'money', row: match, initialPeriod: item.period ?? undefined });
      } else if (item.target === 'ai_agent' && item.scope_id) {
        onSearch({ scope: `bot:${item.scope_id}`, edit: 'ai_agent', ...(item.period ? { period: item.period } : {}) });
      }
    }
  };

  const doClearQueue = async () => {
    setBusyId('clear_queue');
    try {
      const r = await run('usage.clearQueue', { scope: queueScope }, { via: 'click' });
      setClearingQueue(false);
      toast(r.ok ? { text: r.did ?? 'Cleared', kind: 'done' } : refusal(r, "Couldn't clear"));
    } finally {
      setBusyId(null);
    }
  };

  const toggleSubscription = async (checked: boolean) => {
    setBusyId('count_subscription');
    try {
      await saveLimit({ target: 'count_subscription', enabled: checked, scope: scope ?? null });
      toast({ text: checked ? 'Plan runs now count toward limits' : 'Plan runs excluded from limits', kind: 'done' });
    } catch (err) {
      toast({ text: err instanceof Error ? err.message : 'Could not update setting', kind: 'failed' });
    } finally {
      setBusyId(null);
    }
  };

  const showOrigins = data?.scope.kind === 'bot';

  return (
    <div className="lim-stack">
      <div className="lim-bar">
        <span>Showing</span>
        <Select label="Showing" labelHidden look="quiet" value={scope ?? 'company'} options={scopeOptions} onValueChange={onScopeChange} />
      </div>
      {!data && !q.isError && <SkeletonRows label="Loading budgets" />}
      {q.isError && !data && <ReadFault what="Budgets" reads={[q]} inline />}
      {data && (
        <>
            {data.active.length > 0 && (
              <Section name="Stopped right now" count={data.active.length}>
                <div className="lim-card">
                  {data.active.map((item) => (
                    <div key={item.id} className="lim-active-row">
                      <div className="lim-active-left">
                        <span
                          className={`lim-dot${item.kind === 'finance' || item.kind === 'provider_quota' ? ' is-muted' : ''}`}
                          aria-hidden="true"
                        />
                        <div>
                          <div className="lim-title">{item.sentence}</div>
                          <div className="lim-desc">{item.detail}</div>
                        </div>
                      </div>
                      {item.action_label && item.can_act && item.action_kind === 'link' && item.href ? (
                        <Link href={item.href} className="btn btn-sm">
                          {item.action_label}
                        </Link>
                      ) : item.action_label && item.can_act ? (
                        <Button
                          className="btn-sm"
                          busy={busyId === item.id}
                          onClick={() => void onActiveAction(item)}
                        >
                          {item.action_label}
                        </Button>
                      ) : null}
                    </div>
                  ))}
                </div>
              </Section>
            )}

            <Section name="Spending">
              <div className="lim-card">
                {data.money.rows.map((row) => (
                  <div key={row.id} className="lim-row">
                    <div className="lim-col-name">
                      <div className="lim-title">
                        {row.title}
                        {originTag(row.origin, showOrigins)}
                      </div>
                      <div className="lim-desc">{row.subtitle}</div>
                    </div>
                    <div className="lim-col-val">
                      <div className="lim-val">
                        {row.summary}
                        {row.spent_usd != null && !row.redacted && (
                          <span className="lim-meta"> ({fmtMoney(row.spent_usd, { cents: true })} spent)</span>
                        )}
                      </div>
                      {row.percent != null && !row.redacted && (
                        <div className="lim-meter" role="img" aria-label={`${row.percent}% used`}>
                          <div
                            className={`lim-meter-fill${row.percent >= 100 ? ' is-full' : ''}`}
                            style={{ width: `${row.percent}%` }}
                          />
                        </div>
                      )}
                    </div>
                    <div className="lim-meta lim-col-win">{row.window_label}</div>
                    <div className="lim-meta lim-col-beh">{row.behavior}</div>
                    <div className="lim-col-act">
                      {row.href ? (
                        <Link href={row.href} className="btn btn-sm btn-quiet">
                          Open
                        </Link>
                      ) : row.can_edit ? (
                        <Button className="btn-sm" variant="quiet" onClick={() => setEditing({ kind: 'money', row })}>
                          Change
                        </Button>
                      ) : null}
                    </div>
                  </div>
                ))}
                <div className="lim-foot-switch">
                  <div>
                    <div className="lim-title">Count plan runs</div>
                    <div className="lim-desc">
                      Runs on a ChatGPT or Claude plan count at their API price. Turn this off and that spend stays below the cap.
                    </div>
                  </div>
                  <Switch
                    label="Count plan runs"
                    labelHidden
                    checked={data.money.count_subscription}
                    disabled={!data.money.can_toggle_subscription || busyId === 'count_subscription'}
                    onCheckedChange={(v) => void toggleSubscription(v)}
                  />
                </div>
              </div>
            </Section>

            <Section name="Pace">
              <div className="lim-card">
                {data.pace.rows.map((row) => (
                  <div key={row.id}>
                    <div className="lim-row">
                      <div className="lim-col-name">
                        <div className="lim-title">
                          {row.title}
                          {row.origin && row.origin !== 'default' && originTag(row.origin, showOrigins || row.origin === 'company')}
                        </div>
                        <div className="lim-desc">{row.subtitle}</div>
                      </div>
                      <div className="lim-val lim-col-val">{row.summary}</div>
                      <div className="lim-meta lim-col-win">{row.window_label}</div>
                      <div className="lim-meta lim-col-beh">{row.behavior_label}</div>
                      <div className="lim-col-act">
                        {row.can_edit && row.target === 'task_cap' ? (
                          <Button
                            className="btn-sm"
                            variant="quiet"
                            onClick={() => setEditing({ kind: 'task_cap' })}
                          >
                            {row.pairs && row.pairs.length > 0 ? 'Add' : 'Set'}
                          </Button>
                        ) : row.can_edit && row.target === 'pace_override' ? (
                          <Button
                            className="btn-sm"
                            variant="quiet"
                            onClick={() => setEditing({ kind: 'pace', row })}
                          >
                            Change
                          </Button>
                        ) : null}
                      </div>
                    </div>
                    {row.pairs && row.pairs.length > 0 && (
                      <div className="lim-pairs">
                        {row.pairs.map((p) => (
                          <div key={`${p.sender}:${p.receiver}`} className="lim-pair-item">
                            <span>
                              <strong>{p.sender_name}</strong> to <strong>{p.receiver_name}</strong> —{' '}
                              {p.per_day === 0 ? 'Blocked' : `${p.used_today} of ${p.per_day} today`}
                            </span>
                            {p.can_edit && (
                              <Button
                                className="btn-sm"
                                variant="quiet"
                                onClick={() =>
                                  setEditing({
                                    kind: 'task_cap',
                                    sender: p.sender,
                                    receiver: p.receiver,
                                    current: p.per_day,
                                  })
                                }
                              >
                                Change
                              </Button>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </Section>

            <Section name="Safety net">
              <div className="lim-card">
                <div className="lim-safety-body">
                  <div className="lim-safety-head">
                    <div>
                      <div className="lim-title">
                        Runaway guard: {data.safety.turns_per_hour === 0 ? 'no hourly limit' : `${data.safety.turns_per_hour.toLocaleString('en-US')} runs an hour`},{' '}
                        {data.safety.turns_per_day === 0 ? 'no daily limit' : `${data.safety.turns_per_day.toLocaleString('en-US')} a day`}
                        {originTag(data.safety.origin_hour, showOrigins)}
                      </div>
                      <div className="lim-desc">
                        Past either line, the agent stops for review and its queued work is kept. A person releases it or raises the limit.
                      </div>
                      {data.safety.runs_hour != null && data.safety.runs_day != null && (
                        <div className="lim-desc">
                          Recent runs: {data.safety.runs_hour} in the last hour, {data.safety.runs_day} in the last day.
                        </div>
                      )}
                    </div>
                    <div className="lim-safety-acts">
                      {data.safety.can_release && data.scope.kind === 'bot' && (
                        <Button
                          className="btn-sm"
                          busy={busyId === `safety:${data.scope.id}`}
                          onClick={() =>
                            void doReleaseRunaway(data.scope.id, data.scope.label, `safety:${data.scope.id}`, data.safety.hold_id)
                          }
                        >
                          Release incident
                        </Button>
                      )}
                      {data.safety.can_edit && (
                        <Button
                          className="btn-sm"
                          variant="quiet"
                          onClick={() =>
                            setEditing({
                              kind: 'runaway',
                              scopeKind: data.scope.kind === 'bot' ? 'bot' : 'company',
                              scopeId: data.scope.kind === 'bot' ? data.scope.id : 'company',
                              scopeLabel:
                                data.scope.kind === 'bot' ? data.scope.label : 'all agents (company-wide default)',
                            })
                          }
                        >
                          {data.scope.kind === 'team' ? 'Edit company default' : 'Change'}
                        </Button>
                      )}
                    </div>
                  </div>
                  <div className="lim-safety-routine">{data.safety.routine_summary}</div>
                  {data.money.can_toggle_subscription && (
                    <div className="lim-foot-switch">
                      <div>
                        <div className="lim-title">Automatic queue</div>
                        <div className="lim-desc">
                          Cancel queued automatic wakes and waits while keeping tasks, messages, and running work.
                        </div>
                      </div>
                      <Button className="btn-sm" variant="quiet" onClick={() => setClearingQueue(true)}>
                        Clear queue
                      </Button>
                    </div>
                  )}
                </div>
              </div>
            </Section>

            <div className="lim-elsewhere">
              <div className="lim-elsewhere-links">
                <span>Set elsewhere</span>
                {data.set_elsewhere.map((item) => (
                  <span key={item.label}>
                    <Link href={item.href}>{item.label}</Link> — {item.detail}
                  </span>
                ))}
              </div>
              <div className="lim-person-rule">{data.person_rule}</div>
            </div>
        </>
      )}
      {activeEdit && data && (
        <LimitDrawer
          edit={activeEdit}
          catalog={data}
          currentScope={scope}
          people={people}
          onClose={() => {
            setEditing(null);
            if (linkKey) setDismissedLink(linkKey);
          }}
        />
      )}
      {data && (
        <Dialog
          open={clearingQueue}
          onOpenChange={setClearingQueue}
          alert
          title="Clear the automatic queue?"
          description="Cancels queued automatic wakes and waits. Keeps tasks, people's messages and running work."
          actions={
            <>
              <Button variant="quiet" onClick={() => setClearingQueue(false)}>
                Cancel
              </Button>
              <Button variant="primary" busy={busyId === 'clear_queue'} onClick={() => void doClearQueue()}>
                Clear queue
              </Button>
            </>
          }
        >
          {data.scopes.teams.length > 0 && (
            <Select
              label="Applies to"
              value={queueScope}
              options={[
                { value: 'company', label: 'Whole company' },
                ...data.scopes.teams.map((t) => ({ value: `group:${t.id}`, label: t.name })),
              ]}
              onValueChange={setQueueScope}
            />
          )}
        </Dialog>
      )}
    </div>
  );
}
