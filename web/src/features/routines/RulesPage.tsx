import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useState } from 'react';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Link } from '@/kit/Link';
import { MenuItem } from '@/kit/Menu';
import { SkeletonRows } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { CompanyDefaults } from '@/features/permissions/exports';
import { faultHides, List, ReadFault, Section } from '@/pagekinds';
import { hasWho, RULES, type RuleActionFilter, type RuleScope, type RuleTab } from './actions';
import { Find, PartyPick, press, pressOut, RuleRow, useNamer } from './parts';
import {
  constitutionDocQuery,
  constitutionQuery,
  monitorsInventoryInfiniteQuery,
  orgRulesQuery,
  saveConstitutionDoc,
  stageRulesQuery,
  teamsQuery,
  type MonitorInventoryRow,
} from './queries';
import { ReadDocument } from './ReadDocument';
import { RulePanel } from './RulePanel';
import type { OrgRule } from './types';
import { agentWords, doWords, stageParts } from './words';
import './routines.css';

/* Rules: ONE zero-tab flat table of every Rule across the workspace, backed by GET /api/v2/monitors?scope=…
   Scope pills (All, Company, Outside, Pipelines, Agents, System) and a search box. Every click opens a dialog over the
   table or changes a filter: a rule's row (`?panel=`, so Back closes it), Add rule, Defaults (`?panel=defaults`) and
   the constitution; nothing here jumps to another page. Suggested rules wait folded in one line over the table on
   All; filtering by scope leaves the table alone. */

export interface RulesSearch {
  scope?: Exclude<RuleScope, 'all'>;
  /** A filter by what a rule does, kept from older addresses: no control sets it now. */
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
  { value: 'internal', label: 'Company' },
  { value: 'external', label: 'Outside' },
  { value: 'pipelines', label: 'Pipelines' },
  { value: 'agents', label: 'Agents' },
  { value: 'system', label: 'System' },
];

/** What a company or outside rule is checked at when nobody narrowed it: said nowhere, since it says nothing. */
const ORG_DEFAULT_WHEN = 'Before sending or acting';
const ALWAYS = 'Always runs';

const close = () => void press('rules.closePanel', {});

/** The dialog a row opens in place: an org rule, the Health rule, a wake rule, or a stage rule. */
function rulePanelOf(row: MonitorInventoryRow): string {
  if (row.edit_target.kind === 'org_rule') return `org:${row.edit_target.id}`;
  if (row.source_kind === 'wake_rule') return `rule:wake:${row.id}`;
  if (row.scope === 'system' || row.edit_target.kind === 'system') return `rule:system:${row.id}`;
  return `stage:${row.id}`;
}

/** A row's two lines: the rule as a sentence, then (muted) what narrows it, never filler and never the same words. */
function ruleLines(row: MonitorInventoryRow): [string, string] {
  const org = row.source_kind === 'org_rule';
  const first = agentWords((org ? row.only_if : row.when) || row.name || row.where);
  const rawSecond = org ? (row.when === ORG_DEFAULT_WHEN ? '' : row.when) : row.only_if === ALWAYS ? '' : row.only_if;
  const second = rawSecond ? agentWords(rawSecond) : '';
  return [first, second && second !== first ? second : ''];
}

export function RulesPage({ search }: { search: RulesSearch }) {
  const scope: RuleScope = search.scope ?? 'all';
  const action: RuleActionFilter = search.action ?? '';
  const q = search.q ?? '';
  const who = search.who ?? '';
  const nameOf = useNamer();
  const [reviewing, setReviewing] = useState(false);
  const [reading, setReading] = useState(false);
  const [making, setMaking] = useState(false);
  const [readingLaw, setReadingLaw] = useState(false);
  const [whoFor, setWhoFor] = useState<OrgRule | null>(null);
  const navigate = useNavigate();
  const law = useQuery(constitutionQuery).data;

  const invQuery = useInfiniteQuery({
    ...monitorsInventoryInfiniteQuery({ scope, action, q, who }),
    placeholderData: keepPreviousData,
  });
  const items = invQuery.data?.pages.flatMap((p) => p.items) ?? [];
  // none until the rules are read: 0 would say there are none
  const counts = invQuery.data?.pages[0]?.counts;
  const orgSugg = useQuery(orgRulesQuery('suggested'));
  const stageSugg = useQuery(stageRulesQuery('suggested'));
  const pendingSuggestions = (orgSugg.data?.length ?? 0) + (stageSugg.data?.items.length ?? 0);
  // A filter by scope is a look at the table: suggestions stay out of its way unless the address asks for them.
  const filtering = scope !== 'all' || !!action;
  const forced = !!search.suggested;
  const showSuggestBar = forced || (!filtering && pendingSuggestions > 0);
  const suggestionsOpen = forced || (reviewing && !filtering);

  const setList = (next: { scope?: RuleScope; q?: string; suggested?: boolean }) => {
    void press('rules.list', {
      scope: next.scope ?? scope,
      action,
      q: next.q ?? q,
      ...(next.suggested !== undefined ? { suggested: next.suggested } : search.suggested ? { suggested: true } : {}),
    });
  };

  const openPanel = (panel: string) =>
    void navigate({
      to: RULES as never,
      search: {
        ...(search.scope ? { scope: search.scope } : {}),
        ...(search.action ? { action: search.action } : {}),
        ...(search.q ? { q: search.q } : {}),
        ...(search.who ? { who: search.who } : {}),
        ...(search.suggested ? { suggested: true } : {}),
        panel,
      } as never,
    });

  const toggleSuggestions = () => {
    if (!suggestionsOpen) return setReviewing(true);
    setReviewing(false);
    if (forced) setList({ suggested: false });
  };

  // Add rule's quiet ways in: its dialog closes and the other opens over the table.
  const describe = () => {
    close();
    setMaking(true);
  };
  const readDocument = () => {
    close();
    setReading(true);
  };

  return (
    <List
      title="Rules"
      path={RULES}
      className="rr"
      actions={
        <>
          {law && (
            <Button variant="quiet" icon="lock" aria-haspopup="dialog" onClick={() => setReadingLaw(true)}>
              Constitution
            </Button>
          )}
          <Button icon="sliders" aria-haspopup="dialog" aria-pressed={search.panel === 'defaults'} onClick={() => openPanel('defaults')}>
            Defaults
          </Button>
          <Button variant="primary" aria-haspopup="dialog" onClick={() => void press('rules.new', { kind: scope === 'all' ? 'internal' : scope })}>
            Add rule
          </Button>
          {whoFor && <AcceptWho rule={whoFor} onClose={() => setWhoFor(null)} />}
          {reading && <ReadDocument onClose={() => setReading(false)} />}
          {making && <MakeRule onClose={() => setMaking(false)} />}
          {readingLaw && law && <ConstitutionDialog id={law.id} title={law.title} onClose={() => setReadingLaw(false)} />}
          {search.panel === 'defaults' && <DefaultsDialog />}
          {search.panel && search.panel !== 'defaults' && (
            <RulePanel
              key={search.panel}
              panel={search.panel}
              scope={scope}
              shell="dialog"
              rows={items}
              rowsRead={invQuery}
              onDescribe={describe}
              onReadDocument={readDocument}
              onClose={close}
            />
          )}
        </>
      }
      state="ready"
      sections={
        <>
          <div className="rr-bar" role="region" aria-label="Rule filters">
            <Find label="Search rules" value={q} onFind={(words) => setList({ q: words })} />
            <div className="rr-pills" role="group" aria-label="Scope">
              {SCOPE_PILLS.map((p) => {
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
                    <span className="rr-pill-t" data-t={p.label}>{p.label}</span>
                    <span className="rr-pill-n">{counts && (counts[p.value] ?? 0)}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {search.who && (
            <div className="rr-who-bar" role="status">
              <span>{`Filtered for ${nameOf(search.who)}`}</span>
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
            {invQuery.isPending ? (
              <SkeletonRows label="Loading the rules" />
            ) : faultHides(invQuery) ? (
              <ReadFault what="Rules" reads={[invQuery]} />
            ) : items.length === 0 ? (
              <Empty title={q || action || who || scope !== 'all' ? 'No rule matches' : 'No rules yet'} />
            ) : (
              <div className="rr-table" role="table" aria-label="Rules">
                <div className="rr-tr is-head" role="row">
                  <span role="columnheader">Rule</span>
                  <span role="columnheader">Applies to</span>
                  <span role="columnheader">Then</span>
                </div>
                {items.map((row) => {
                  const panel = rulePanelOf(row);
                  const [line, sub] = ruleLines(row);
                  return (
                    <div
                      key={`${row.source_kind}:${row.id}`}
                      role="row"
                      tabIndex={0}
                      aria-haspopup="dialog"
                      className={['rr-tr', !row.enabled && 'is-off', search.panel === panel && 'is-selected'].filter(Boolean).join(' ')}
                      data-target={`rule:${row.id}`}
                      onClick={() => openPanel(panel)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          openPanel(panel);
                        }
                      }}
                    >
                      <span className="rr-c-rule" role="cell">
                        <span className="rr-c-line">
                          <span className="rr-c-text" title={line}>
                            {line}
                          </span>
                          {!row.enabled && <span className="rr-off">Off</span>}
                        </span>
                        {sub && (
                          <span className="rr-c-sub" title={sub}>
                            {sub}
                          </span>
                        )}
                      </span>
                      <span className="rr-c-where" role="cell" title={row.where}>
                        {agentWords(row.where)}
                      </span>
                      <span className="rr-c-do" role="cell">
                        {doWords(row.do, row.action)}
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
      panel={null}
    />
  );
}

/** Company defaults, over the table: the access every new member and agent starts with. */
function DefaultsDialog() {
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && close()}
      title="Company defaults"
      className="rr modal-wide rr-defaults"
      actions={
        <Button variant="quiet" onClick={close}>
          Close
        </Button>
      }
    >
      <CompanyDefaults />
    </Dialog>
  );
}

/** The human-written constitution at the root of Rules, edited in plain Markdown right in place. */
function ConstitutionDialog({ id, title, onClose }: { id: string; title: string; onClose: () => void }) {
  const doc = useQuery(constitutionDocQuery(id));
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const body = draft ?? doc.data?.body ?? '';
  const dirty = draft !== null && doc.data !== undefined && draft !== doc.data.body;

  const save = async () => {
    if (!doc.data || !dirty) return;
    setBusy(true);
    try {
      await saveConstitutionDoc(id, body, doc.data.version);
      setDraft(null);
      toast({ text: 'Saved', kind: 'done' });
      onClose();
    } catch (err) {
      toast({ text: err instanceof Error && err.message ? err.message : "Couldn't save the constitution", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={title}
      description="Human-written in plain Markdown. Only people can change it."
      className="rr modal-wide rr-law"
      actions={
        <>
          <Button variant="quiet" onClick={onClose}>
            {dirty ? 'Cancel' : 'Close'}
          </Button>
          {doc.data && (
            <Button variant="primary" busy={busy} disabled={!dirty} onClick={() => void save()}>
              Save
            </Button>
          )}
        </>
      }
    >
      <div className="rr-law-text" aria-busy={doc.isPending || undefined}>
        {doc.data ? (
          <textarea
            className="rr-law-edit"
            aria-label={title}
            value={body}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="Write your company's core principles in Markdown…"
            rows={14}
            autoFocus
          />
        ) : doc.isError ? (
          <p className="row-sub">Couldn't load the constitution</p>
        ) : null}
      </div>
    </Dialog>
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

