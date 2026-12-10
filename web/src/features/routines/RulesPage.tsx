import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useState, type ReactNode } from 'react';
import { run } from '@/actions';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { MenuItem } from '@/kit/Menu';
import { Row } from '@/kit/Row';
import { Select } from '@/kit/Select';
import { LinksEntry } from '@/features/company/exports';
import { plainClick } from '@/conversation/FileLink';
import { CompanyDefaults } from '@/features/permissions/exports';
import { List, PageMore, Section, SidePanel } from '@/pagekinds';
import { hasWho, RULES, type RuleActionFilter, type RuleScope, type RuleTab } from './actions';
import { Find, PartyPick, press, pressOut, RuleRow, useConfirmRemove } from './parts';
import {
  constitutionQuery,
  monitorsInventoryInfiniteQuery,
  orgRulesQuery,
  stageRulesQuery,
  teamsQuery,
  type MonitorInventoryRow,
} from './queries';
import { ReadDocument } from './ReadDocument';
import { RulePanel } from './RulePanel';
import type { OrgRule } from './types';
import { agentWords, stageParts } from './words';
import './routines.css';

/* Rules: ONE zero-tab flat table of every Rule across the workspace, backed by GET /api/v2/monitors?scope=…
   Scope filter pills (All, Internal, External, Pipelines, Agents, System), search box, All actions dropdown,
   + Add rule panel, Defaults (the company's access defaults, `?panel=defaults`), and a link to Caps & Budgets. Suggested
   rules wait folded in one line over the table on All; filtering by scope or action leaves the table alone. */

export interface RulesSearch {
  scope?: Exclude<RuleScope, 'all'>;
  action?: Exclude<RuleActionFilter, ''>;
  panel?: string;
  /** Optional party filter preserved from legacy bookmarks (`group:<id>`, `bot:<id>`, `human:<id>`). */
  who?: string;
  q?: string;
  /** The suggested rules open over the table: `?suggested=1`, or a legacy `?tab=suggested`. */
  suggested?: true;
  /** Legacy `?tab=` accepted only long enough for the route to redirect `due`/`on-tasks` to Routines. */
  tab?: Exclude<RuleTab, ''>;
}

/** Every word searched for is in the text, in any order. */
export const hasWords = (text: string, q: string | undefined) => !q || q.toLowerCase().split(/\s+/).every((w) => text.toLowerCase().includes(w));

const SCOPE_PILLS: readonly { value: RuleScope; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'internal', label: 'Internal' },
  { value: 'external', label: 'External' },
  { value: 'pipelines', label: 'Pipelines' },
  { value: 'agents', label: 'Agents' },
  { value: 'system', label: 'System' },
];

const ACTION_OPTIONS: readonly { value: RuleActionFilter; label: string }[] = [
  { value: '', label: 'All actions' },
  { value: 'wake', label: 'Wake' },
  { value: 'block', label: 'Block' },
  { value: 'hold', label: 'Hold' },
  { value: 'move_forward', label: 'Move forward' },
  { value: 'create_task', label: 'Create task' },
  { value: 'note', label: 'Note' },
];

const DO_WORDS: Record<string, string> = {
  wake: 'Wake',
  wake_owner: 'Wake owner',
  tell_manager: 'Wake manager',
  wake_manager: 'Wake manager',
  leave_alone: 'Leave alone',
  block: 'Block',
  escalate: 'Escalate',
  hold: 'Hold',
  ask: 'Leave for you',
  warn: 'Ask: block or not',
  note: 'Note',
  ignore: 'Archive',
  move_forward: 'Move forward',
  create_task: 'Create task',
  file: 'Create task',
};

const COST_WORDS: Record<string, string> = {
  free: 'Free',
  decision_model: 'Decision model',
};

const close = () => void press('rules.closePanel', {});

function doLabel(row: MonitorInventoryRow): string {
  return DO_WORDS[row.do] ?? DO_WORDS[row.action] ?? row.do;
}

function costLabel(cost: string): string {
  return COST_WORDS[cost] ?? cost;
}

export function RulesPage({ search }: { search: RulesSearch }) {
  const scope: RuleScope = search.scope ?? 'all';
  const action: RuleActionFilter = search.action ?? '';
  const q = search.q ?? '';
  const who = search.who ?? '';
  const [reviewing, setReviewing] = useState(false);
  const [reading, setReading] = useState(false);
  const [making, setMaking] = useState(false);
  const [whoFor, setWhoFor] = useState<OrgRule | null>(null);
  const remove = useConfirmRemove();
  const navigate = useNavigate();

  const invQuery = useInfiniteQuery({
    ...monitorsInventoryInfiniteQuery({ scope, action, q, who }),
    placeholderData: keepPreviousData,
  });
  const items = invQuery.data?.pages.flatMap((p) => p.items) ?? [];
  const counts = invQuery.data?.pages[0]?.counts ?? {
    all: 0,
    internal: 0,
    external: 0,
    pipelines: 0,
    agents: 0,
    system: 0,
  };
  const orgSugg = useQuery(orgRulesQuery('suggested'));
  const stageSugg = useQuery(stageRulesQuery('suggested'));
  const pendingSuggestions = (orgSugg.data?.length ?? 0) + (stageSugg.data?.items.length ?? 0);
  // A filter by scope or action is a look at the table: suggestions stay out of its way unless the address asks for them.
  const filtering = scope !== 'all' || !!action;
  const forced = !!search.suggested;
  const showSuggestBar = forced || (!filtering && pendingSuggestions > 0);
  const suggestionsOpen = forced || (reviewing && !filtering);

  const setList = (next: { scope?: RuleScope; action?: RuleActionFilter; q?: string; suggested?: boolean }) => {
    void press('rules.list', {
      scope: next.scope ?? scope,
      action: next.action ?? action,
      q: next.q ?? q,
      ...(next.suggested !== undefined ? { suggested: next.suggested } : search.suggested ? { suggested: true } : {}),
    });
  };

  const openRow = (row: MonitorInventoryRow) => {
    const t = row.edit_target;
    if (t.kind === 'org_rule') {
      void navigate({
        to: RULES as never,
        search: {
          ...(search.scope ? { scope: search.scope } : {}),
          ...(search.action ? { action: search.action } : {}),
          ...(search.q ? { q: search.q } : {}),
          ...(search.who ? { who: search.who } : {}),
          panel: `org:${t.id}`,
        } as never,
      });
      return;
    }
    if (t.kind === 'stage') {
      void navigate({
        to: `/tasks/${encodeURIComponent(t.pipeline_id)}` as never,
        search: { panel: `stage:${t.stage_id}` } as never,
      });
      return;
    }
    if (t.kind === 'agent') {
      void navigate({
        to: `/team/${encodeURIComponent(t.bot)}` as never,
        search: { tab: 'settings' } as never,
      });
      return;
    }
    if (t.kind === 'wake_rule') {
      void navigate({ to: '/company/routines' as never });
      return;
    }
    if (t.kind === 'system') {
      void navigate({ to: '/settings/health' as never });
      return;
    }
    if (t.kind === 'task') {
      void navigate({ to: `/task/${encodeURIComponent(t.task_id)}` as never });
      return;
    }
    void navigate({
      to: RULES as never,
      search: {
        ...(search.scope ? { scope: search.scope } : {}),
        ...(search.action ? { action: search.action } : {}),
        ...(search.q ? { q: search.q } : {}),
        ...(search.who ? { who: search.who } : {}),
        panel: `stage:${row.id}`,
      } as never,
    });
  };

  const toggleSuggestions = () => {
    if (!suggestionsOpen) return setReviewing(true);
    setReviewing(false);
    if (forced) setList({ suggested: false });
  };

  const openDefaults = () =>
    void navigate({
      to: RULES as never,
      search: {
        ...(search.scope ? { scope: search.scope } : {}),
        ...(search.action ? { action: search.action } : {}),
        ...(search.q ? { q: search.q } : {}),
        ...(search.who ? { who: search.who } : {}),
        ...(search.suggested ? { suggested: true } : {}),
        panel: 'defaults',
      } as never,
    });

  const add = (
    <Button variant="primary" onClick={() => void press('rules.new', { kind: scope === 'all' ? 'internal' : scope })}>
      Add rule
    </Button>
  );

  return (
    <List
      title="Rules"
      path={RULES}
      className="rr"
      actions={
        <>
          <Button icon="sliders" aria-pressed={search.panel === 'defaults'} onClick={openDefaults}>
            Defaults
          </Button>
          {add}
          {remove.node}
          {whoFor && <AcceptWho rule={whoFor} onClose={() => setWhoFor(null)} />}
          {reading && <ReadDocument onClose={() => setReading(false)} />}
          {making && <MakeRule onClose={() => setMaking(false)} />}
        </>
      }
      more={
        <PageMore>
          <MenuItem label="Add due date" icon="calendar" onSelect={() => void press('rules.newDue', {})} />
          <MenuItem label="Add document" icon="file" onSelect={() => setReading(true)} />
          <MenuItem label="Make this a rule" icon="edit" onSelect={() => setMaking(true)} />
          <MenuItem label="Company defaults" icon="sliders" onSelect={openDefaults} />
          <LinksEntry />
        </PageMore>
      }
      state="ready"
      sections={
        <>
          <Constitution />
          <div className="rr-bar" role="region" aria-label="Rule filters">
            <Find label="Search rules" value={q} onFind={(words) => setList({ q: words })} />
            <div className="rr-action">
              <Select label="Action" labelHidden options={ACTION_OPTIONS} value={action} onValueChange={(v) => setList({ action: v })} />
            </div>
            <div className="rr-pills" role="group" aria-label="Scope">
              {SCOPE_PILLS.map((p) => {
                const count = counts[p.value] ?? 0;
                const on = scope === p.value;
                return (
                  <button
                    key={p.value}
                    type="button"
                    className={on ? 'rr-pill is-on' : 'rr-pill'}
                    aria-pressed={on}
                    data-target={`scope:${p.value}`}
                    onClick={() => setList({ scope: p.value })}
                  >
                    <span>{p.label}</span>
                    <span className="rr-pill-n">{count}</span>
                  </button>
                );
              })}
            </div>
            <span className="grow" />
            <Link className="rr-limits" href="/permissions?tab=caps">
              <Icon name="sliders" />
              <span>Limits</span>
            </Link>
          </div>

          {search.who && (
            <div className="rr-who-bar" role="status">
              <span>{`Filtered for ${search.who}`}</span>
              <button type="button" className="verb" onClick={() => void press('rules.pickScope', { who: '*' })}>
                Clear
              </button>
            </div>
          )}

          {showSuggestBar && (
            <div className="rr-sugg-bar" data-target="section:suggested-bar">
              <span className="rr-sugg-dot" aria-hidden="true" />
              <span className="rr-sugg-text">
                {pendingSuggestions
                  ? `${pendingSuggestions} suggested ${pendingSuggestions === 1 ? 'rule' : 'rules'} waiting`
                  : 'No suggested rules waiting'}
              </span>
              <Button variant="quiet" aria-expanded={suggestionsOpen} aria-controls="rr-suggested" onClick={toggleSuggestions}>
                {suggestionsOpen ? 'Hide' : 'Review'}
              </Button>
            </div>
          )}
          {showSuggestBar && suggestionsOpen && <SuggestedBanner q={q} forced={forced} onAcceptWho={setWhoFor} />}

          <section className="rr-table-wrap" aria-label="All rules">
            {items.length === 0 ? (
              <Empty title={q || action || who || scope !== 'all' ? 'No rule matches' : 'No rules yet'} />
            ) : (
              <div className="rr-table" role="table" aria-label="Rules">
                <div className="rr-tr is-head" role="row">
                  <span role="columnheader">Name</span>
                  <span role="columnheader">Where</span>
                  <span role="columnheader">When</span>
                  <span role="columnheader">Only if</span>
                  <span role="columnheader">Do</span>
                  <span role="columnheader">Cost</span>
                  <span role="columnheader">Last</span>
                </div>
                {items.map((row) => {
                  const selected =
                    (row.edit_target.kind === 'org_rule' && search.panel === `org:${row.edit_target.id}`) ||
                    (row.source_kind === 'stage_rule' && search.panel === `stage:${row.id}`);
                  const title = agentWords(row.name || row.only_if || row.where);
                  return (
                    <div
                      key={`${row.source_kind}:${row.id}`}
                      role="row"
                      tabIndex={0}
                      className={['rr-tr', !row.enabled && 'is-off', selected && 'is-selected'].filter(Boolean).join(' ')}
                      data-target={`rule:${row.id}`}
                      onClick={() => openRow(row)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          openRow(row);
                        }
                      }}
                    >
                      <span className="rr-c-name" role="cell" title={title}>
                        {title}
                      </span>
                      <span className="rr-c-where" role="cell" title={row.where}>
                        {agentWords(row.where)}
                      </span>
                      <span className="rr-c-when" role="cell" title={row.when}>
                        {agentWords(row.when)}
                      </span>
                      <span className={row.only_if ? 'rr-c-if' : 'rr-c-if is-free'} role="cell" title={row.only_if || 'Always runs'}>
                        {row.only_if ? agentWords(row.only_if) : 'Always runs'}
                      </span>
                      <span className="rr-c-do" role="cell">
                        {doLabel(row)}
                      </span>
                      <span className={row.cost === 'free' ? 'rr-c-cost is-free' : 'rr-c-cost'} role="cell">
                        {costLabel(row.cost)}
                      </span>
                      <span className="rr-c-last" role="cell">
                        {row.last ? <Ago at={row.last} /> : 'Never'}
                      </span>
                    </div>
                  );
                })}
              </div>
            )}
            {invQuery.hasNextPage && (
              <div className="rr-more">
                <Button variant="quiet" busy={invQuery.isFetchingNextPage} onClick={() => void invQuery.fetchNextPage()}>
                  Load more
                </Button>
              </div>
            )}
          </section>
        </>
      }
      panel={
        search.panel === 'defaults' ? (
          <SidePanel className="rr" title="Company defaults" target="panel:rules-defaults" onClose={close}>
            <CompanyDefaults />
          </SidePanel>
        ) : (
          search.panel && <RulePanel key={search.panel} panel={search.panel} scope={scope} onClose={close} />
        )
      }
    />
  );
}

/** The suggested rules, opened from the one-line bar over the table: accept or set aside each in place. */
function SuggestedBanner({ q, forced, onAcceptWho }: { q: string; forced: boolean; onAcceptWho: (rule: OrgRule) => void }) {
  const orgSugg = useQuery(orgRulesQuery('suggested'));
  const stageSugg = useQuery(stageRulesQuery('suggested'));
  const live = useQuery(stageRulesQuery('active')).data?.items ?? [];
  const teams = useQuery(teamsQuery).data ?? [];
  const team = (id: string) => teams.find((g) => g.id === id)?.name;
  const navigate = useNavigate();

  const orgs = (orgSugg.data ?? []).filter((r) => hasWords(`${r.text} ${r.description ?? ''}`, q));
  const stages = (stageSugg.data?.items ?? []).filter((r) => hasWords([r.name, ...stageParts(r, team)].join(' '), q));
  const n = orgs.length + stages.length;

  if (!n && !forced) return null;
  const cols = { who: true, at: true };
  return (
    <div id="rr-suggested" className="rr-sugg">
    <Section name="Suggested" count={n} target="section:suggested">
      {n === 0 ? (
        <p className="rr-none row-sub">No suggestions</p>
      ) : (
        <>
          {orgs.map((r) => (
            <RuleRow
              key={r.id}
              how={r.if_broken === 'escalate' && r.reviewer ? 'person' : 'model'}
              by={r.reviewer ? `human:${r.reviewer.id}` : null}
              parts={[agentWords(r.text)]}
              cols={cols}
              who={r.suggested_by}
              at={r.created_at ? <Ago at={r.created_at} /> : ''}
              verb={
                r.bound
                  ? r.clerk_task
                    ? { label: 'Open task', onClick: () => void navigate({ to: '/task/$task', params: { task: r.clerk_task ?? '' } }) }
                    : undefined
                  : { label: 'Add', onClick: () => (hasWho(r) ? void press('rules.accept', { rule: r.id, kind: 'org' }) : onAcceptWho(r)) }
              }
              more={<MenuItem label="Set aside" icon="archive" onSelect={() => void press('rules.skip', { rule: r.id, kind: 'org' })} />}
              target={`rule:${r.id}`}
            />
          ))}
          {stages.map((r) => {
            const was = r.suggests ? live.find((x) => x.id === r.suggests) : undefined;
            const retires = !!r.suggests && !!r.then_params?.retire;
            const shown = retires && was ? was : r;
            return (
              <RuleRow
                key={r.id}
                how={shown.jev ? 'model' : 'fixed'}
                parts={retires ? [`Retire: ${stageParts(shown, team)[0] ?? ''}`, ...stageParts(shown, team).slice(1)] : stageParts(r, team)}
                cost={!!shown.jev}
                cols={cols}
                who={r.created_by}
                at={r.updated_at ? <Ago at={r.updated_at} /> : ''}
                to={RULES}
                search={{ ...(q ? { q } : {}), panel: `stage:${r.id}` }}
                verb={{ label: retires ? 'Retire' : r.suggests ? 'Accept change' : 'Add', onClick: () => void press('rules.accept', { rule: r.id, kind: 'stage' }) }}
                more={<MenuItem label="Set aside" icon="archive" onSelect={() => void press('rules.skip', { rule: r.id, kind: 'stage' })} />}
                target={`rule:${r.id}`}
              />
            );
          })}
        </>
      )}
    </Section>
    </div>
  );
}

/** The constitution at the root of Rules: the locked doc only people change. Nothing until the company has one. */
function Constitution() {
  const doc = useQuery(constitutionQuery).data;
  if (!doc) return null;
  return (
    <Row
      className="rule rr-law"
      title={doc.title}
      href={`/library/${encodeURIComponent(doc.id)}`}
      target="constitution"
      onClick={(e) => {
        // read over Rules; a new-tab click opens it in Library, where an owner changes it
        if (!plainClick(e)) return;
        e.preventDefault();
        void run('docs.preview', { doc: doc.id }, { via: 'click' });
      }}
    >
      <span className="rule-how" title="Only people change it">
        <Icon name="lock" />
      </span>
      <span className="row-title">{doc.title}</span>
    </Row>
  );
}

/** "Make this a rule": the words go to the Rules owner, who drafts the rule and asks for one OK; then a link to its task. */
function MakeRule({ onClose }: { onClose: () => void }) {
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [task, setTask] = useState<string | null>(null);
  const ready = text.trim().length >= 3;
  const go = async () => {
    setBusy(true);
    const r = await pressOut<{ task_id: string }>('rules.make', { text: text.trim() });
    setBusy(false);
    if (r?.out) setTask(r.out.task_id);
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Make this a rule"
      description={task ? 'The Rules owner drafts it and asks you to OK it.' : undefined}
      actions={
        task ? (
          <>
            <Link className="verb" href={`/task/${encodeURIComponent(task)}`} onClick={onClose}>
              Open task
            </Link>
            <Button variant="primary" onClick={onClose}>
              Done
            </Button>
          </>
        ) : (
          <>
            <Button variant="quiet" onClick={onClose}>
              Cancel
            </Button>
            <Button variant="primary" busy={busy} disabled={!ready} onClick={() => go()}>
              Send
            </Button>
          </>
        )
      }
    >
      {!task && (
        <div className="rr-form">
          <Field label="Rule" area value={text} onValueChange={setText} placeholder="Refunds over $100 go to Ben first" autoFocus />
        </div>
      )}
    </Dialog>
  );
}

/** A suggestion that names no one is added once someone is picked to follow it (the server takes none without). */
function AcceptWho({ rule, onClose }: { rule: OrgRule; onClose: () => void }) {
  const [who, setWho] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const add = async () => {
    setBusy(true);
    const ok = await press('rules.accept', { rule: rule.id, kind: 'org', who });
    setBusy(false);
    if (ok) onClose();
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Who follows it?"
      description={agentWords(rule.text)}
      actions={
        <>
          <Button variant="quiet" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" busy={busy} disabled={!who.length} onClick={() => add()}>
            Add
          </Button>
        </>
      }
    >
      <div className="rr-form">
        <PartyPick label="Who" value={who} onChange={setWho} />
      </div>
    </Dialog>
  );
}

// Keep unused ReactNode import check clean when future slots are added.
export type RulesSlot = ReactNode;
