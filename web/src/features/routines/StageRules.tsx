import { useQuery } from '@tanstack/react-query';
import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { ApiError } from '@/api/client';
import type { StagePreviewAnswer } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { Select } from '@/kit/Select';
import { press, RemoveItem, RuleRow, useConfirmRemove } from './parts';
import { previewStage, stageRulesQuery, teamsQuery } from './queries';
import { useStageRuleForm, type StageEvent } from './RulePanel';
import type { StageRule } from './types';
import { stageParts, wireWords } from './words';
import './routines.css';

type Req = Record<string, unknown>;

/** A stage's own record from the pipeline (GET /api/v2/pipelines/{id}): what it takes to leave it, and what it does as
    a task enters. */
export interface StageLeave {
  requirements?: readonly Req[];
  by_hand?: boolean;
  on_enter?: Record<string, unknown>;
}

/** A stage's Skip this stage when as edited: its question ('' retires the rule), and the rule it was when the first
    edit was made (none: there was none), so a save over a rule someone changed since is refused, not lost. */
export interface SkipDraft {
  text: string;
  ruleId: string | null;
  revision: number | null;
  /** The question as it was read. */
  was: string;
}

/** What the stage editor changes, held in the pipeline's one draft until Save. A field left out is the saved one. */
export interface StageEdits {
  requirements?: readonly Req[];
  on_enter?: Record<string, unknown>;
  skip?: SkipDraft;
}

/** The longest Skip this stage when, and the longest Ready to leave when one may write (the server's TEXT_MAX). */
export const RULE_TEXT_MAX = 1000;
const TOO_LONG = `${RULE_TEXT_MAX} characters at most`;

// the old pipeline editor's requirement kinds (PE_KINDS), and a GitHub item's conditions by the same names
const KINDS: Record<string, string> = {
  owner_done: 'Owner says done',
  ok: 'OK from someone',
  linked_done: 'Linked work done',
  page: 'A page',
  related_input: 'Related input',
  pr_open: 'PR open',
  checks_pass: 'Checks pass',
  pr_merged: 'PR merged',
  in_release: 'In a release',
  check: 'Decision model check',
};
/** Never pushed past: a person cannot wave these through (backend/item_sources/github.py, can_push_past="never"). */
const HARD = new Set(['pr_merged', 'in_release']);

const str = (v: unknown) => (typeof v === 'string' ? v.trim() : '');
const settingsOf = (q: Req) => (q.settings ?? {}) as Record<string, unknown>;
/** A GitHub condition stored as `{ kind: 'item', condition }`, or the bare kind older records carry. */
const conditionOf = (q: Req) => (str(q.kind) === 'item' ? str(q.condition) : str(q.kind));
const peopleOnly = (q: Req) => (str(q.kind) === 'ok' || str(q.kind) === 'page') && str(q.who_oks) === 'people_only';
const isCheck = (q: Req) => str(q.kind) === 'check';
/** A check's question as written (untrimmed). */
const rubricOf = (q: Req | undefined) => {
  const said = q ? settingsOf(q).rubric : '';
  return typeof said === 'string' ? said : '';
};
/** The gates and what the stage does on enter, without its checks: what a skip's eligibility reads. */
const gatesOf = (reqs: readonly Req[], on: Record<string, unknown>) => JSON.stringify([reqs.filter((q) => !isCheck(q)), on]);

/** A requirement in words: "Approve <page>", its own line, or its kind's (or its condition's) name. */
export function leaveWords(q: Req): string {
  const kind = str(q.kind);
  if (kind === 'page' && str(settingsOf(q).document)) return `Approve ${str(settingsOf(q).document)}`;
  if (str(q.line)) return str(q.line);
  if (kind === 'ok' && peopleOnly(q)) return 'Person OK';
  if (kind === 'item') return KINDS[str(q.condition)] || str(q.condition) || 'An item';
  return KINDS[kind] || kind;
}

/** Whether nobody moves a task past it: the record says so, or its condition is one that never may. */
export const lockedReq = (q: Req) => q.can_push_past === false || HARD.has(conditionOf(q));

/** What a stage does on enter, in words. */
function enterWords(on: Record<string, unknown>, pipelineName: (id: string) => string): string {
  if (str(on.act) === 'github.queue') return 'Queue PRs on enter';
  if (str(on.file_into)) return `File into ${pipelineName(str(on.file_into))}`;
  return 'Acts on enter';
}

/**
 * Why the stage cannot carry a Skip this stage when, as the server's 422 says it (backend/stage_rules.py skip_problem),
 * from the draft: the first work stage, a stage that acts on enter, or one with a gate nobody pushes past or only a
 * person OKs. '' when it can.
 */
export function skipBlocked(stage: { name: string; first: boolean; on_enter: Record<string, unknown>; requirements: readonly Req[] }, pipelineName: (id: string) => string = (id) => id): string {
  const name = stage.name.trim() || 'This stage';
  if (stage.first) return `${name} is the pipeline's first stage: a new task would skip it as it is filed.`;
  if (Object.keys(stage.on_enter).length) {
    const what = str(stage.on_enter.act) === 'github.queue' ? 'queues PRs to merge' : str(stage.on_enter.file_into) ? `files a task into ${pipelineName(str(stage.on_enter.file_into))}` : 'does something';
    return `${name} ${what} when a task enters it: a skip would leave that undone.`;
  }
  for (const q of stage.requirements) {
    if (HARD.has(conditionOf(q))) return `${name} has ${leaveWords(q)}, which nobody moves a task past.`;
    if (peopleOnly(q)) return `${name} has ${leaveWords(q)}, which only a person OKs.`;
  }
  return '';
}

/** The stage's one live Skip this stage when rule, if it has one. */
export const skipRuleOn = (rules: readonly StageRule[], pipeline: string, stage: string) =>
  rules.find((r) => r.then === 'skip' && r.pipeline_id === pipeline && r.stages.includes(stage) && r.status === 'active');

/** A rule that acts as a task enters the stage; the rest (a snooze, a timer) are on the Rules page. Nothing on the server fires on leaving. */
const entering = (r: StageRule) => r.event.split(',').includes('enters');
const EVENT: StageEvent = 'enters';

/** Does this rule act on the stage: its own stage, every stage of its pipeline, or every pipeline. */
const holds = (r: StageRule, pipeline: string, stage: string) =>
  r.scope === 'company' || (r.pipeline_id === pipeline && (r.scope === 'pipeline' || !r.stages.length || r.stages.includes(stage)));

/** The hard gates one press adds: a flat list, nothing nested. */
type Gate = { key: string; label: string; sub: string; has: (reqs: readonly Req[], on: Record<string, unknown>) => boolean };
const GATES: Gate[] = [
  { key: 'ok', label: 'Person OK', sub: 'A person OKs each task before it moves on', has: (reqs) => reqs.some((q) => str(q.kind) === 'ok' && peopleOnly(q)) },
  { key: 'pr_merged', label: 'PR merged', sub: 'Every linked PR is merged', has: (reqs) => reqs.some((q) => conditionOf(q) === 'pr_merged') },
  { key: 'in_release', label: 'In a release', sub: 'Every linked PR shipped in a release', has: (reqs) => reqs.some((q) => conditionOf(q) === 'in_release') },
  { key: 'queue', label: 'Queue PRs on enter', sub: 'Queues the linked PRs to merge as a task enters', has: (_r, on) => str(on.act) === 'github.queue' },
  { key: 'file', label: 'File into…', sub: 'Files a linked task into another pipeline as a task enters', has: (_r, on) => !!str(on.file_into) },
];

const X = ({ d }: { d: string }) => (
  <svg className="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={d} />
  </svg>
);
// more.js ICO: the marks the shared icon set does not have
const ENTER = <X d="M3.5 12h10.5M10.5 8l4 4-4 4M19.5 4.5v15" />;
const LEAVE = <X d="M4.5 4.5v15M9.5 12h11M16.5 8l4 4-4 4" />;
const SKIP = <X d="M5 6l6 6-6 6M13 6l6 6-6 6" />;
const GATE = <X d="M5 20V9a7 7 0 0 1 14 0v11M3.5 20h17" />;

export type StageRulesProps = {
  pipeline: string;
  stage: string;
  /** The stage's name, for the reasons a skip cannot be set. */
  stageName?: string;
  /** The stage as saved. */
  leave?: StageLeave;
  /** The unsaved edits in the pipeline's draft. */
  edits?: StageEdits;
  /** Changes the draft; left out, the stage reads only. */
  onEdit?: (next: StageEdits) => void;
  /** The pipeline's first work stage: a new task would skip it as it is filed. */
  first?: boolean;
  /** The pipeline's other pipelines, for File into. */
  pipelines?: readonly { id: string; name: string }[];
  /** The pipeline is saving: nothing changes until it is done. */
  saving?: boolean;
  /** The stages were added, removed, reordered or made side stages since the save: a test reads the saved ones. */
  reshaped?: boolean;
};

/**
 * A stage's rules in the pipeline editor, one column, in the order a task meets them: Skip this stage when (a plain
 * question for the decision model, with the stage's other rules on entering under it), Hard gates (chips, and one flat
 * Add hard gate list), Ready to leave when (the stage's decision model check), and Test on last 5 tasks, folded until
 * pressed. Every edit goes to the pipeline's draft and is saved with the pipeline.
 */
export function StageRules({ pipeline, stage, stageName = '', leave, edits = {}, onEdit, first = false, pipelines = [], saving = false, reshaped = false }: StageRulesProps) {
  const q = useQuery(stageRulesQuery('active'));
  const teams = useQuery(teamsQuery).data ?? [];
  const team = (id: string) => teams.find((g) => g.id === id)?.name;
  const remove = useConfirmRemove();
  /** The editor that is open: a new rule, or a rule. */
  const [open, setOpen] = useState<{ rule?: StageRule } | null>(null);
  const all = q.data?.items ?? [];
  const saved = skipRuleOn(all, pipeline, stage);
  const rules = all.filter((r) => holds(r, pipeline, stage) && entering(r) && r.then !== 'skip');
  const editable = !!onEdit && !saving;
  const pipelineName = (id: string) => pipelines.find((x) => x.id === id)?.name ?? id;

  const reqs = edits.requirements ?? leave?.requirements ?? [];
  const onEnter = edits.on_enter ?? leave?.on_enter ?? {};
  const skip = edits.skip?.text ?? saved?.jev ?? '';
  // The first check is Ready to leave when. Cleared, it stays in its place with no words (the save leaves it out), so
  // a second check never moves into its box; the rest are listed under it, each with its own box and Remove.
  const checkAt = reqs.findIndex(isCheck);
  const rubric = rubricOf(reqs[checkAt]);
  const savedRubric = rubricOf((leave?.requirements ?? []).find(isCheck));
  const extras = reqs.flatMap((x, i) => (isCheck(x) && i !== checkAt ? [i] : []));
  const blocked = skipBlocked({ name: stageName, first, on_enter: onEnter, requirements: reqs }, pipelineName);
  const change = (patch: StageEdits) => onEdit?.({ ...edits, ...patch });
  // A test reads the saved gates and order: changed ones would make its skip answers wrong.
  const unsaved = reshaped || gatesOf(reqs, onEnter) !== gatesOf(leave?.requirements ?? [], leave?.on_enter ?? {});

  /** The question as edited, with the rule it was at the first edit: a later save is checked against that rule. */
  const setSkip = (text: string) => change({ skip: { ...(edits.skip ?? { ruleId: saved?.id ?? null, revision: saved?.revision ?? null, was: saved?.jev ?? '' }), text } });
  const setCheck = (at: number, text: string) => change({ requirements: reqs.map((x, i) => (i === at ? { ...x, settings: { ...settingsOf(x), rubric: text } } : x)) });
  const setRubric = (text: string) => {
    if (checkAt >= 0) return setCheck(checkAt, text);
    if (text) change({ requirements: [...reqs, { kind: 'check', settings: { rubric: text } }] });
  };
  const addGate = (key: string) => {
    if (key === 'ok') return change({ requirements: [...reqs, { kind: 'ok', who_oks: 'people_only' }] });
    if (key === 'pr_merged' || key === 'in_release') return change({ requirements: [...reqs, { kind: 'item', source: 'github', condition: key }] });
    if (key === 'queue') return change({ on_enter: { act: 'github.queue' } });
    const target = pipelines.find((x) => x.id !== pipeline);
    if (!target) return;
    // A stage that files a task always has Linked work done among its requirements (the server refuses one without).
    change({ on_enter: { file_into: target.id }, ...(reqs.some((x) => str(x.kind) === 'linked_done') ? {} : { requirements: [...reqs, { kind: 'linked_done' }] }) });
  };

  const row = (r: StageRule) => (
    <RuleRow
      key={r.id}
      how={r.jev ? 'model' : 'fixed'}
      parts={stageParts(r, team)}
      cost={!!r.jev}
      off={!!r.not_acting}
      target={`rule:${r.id}`}
      more={
        editable && r.can_edit !== false && !r.id.startsWith('tmp:') ? (
          <>
            <MenuItem label="Edit" onSelect={() => setOpen({ rule: r })} />
            <RemoveItem onSelect={() => remove.confirm(r.name || 'this rule', () => void press('rules.remove', { rule: r.id, kind: 'stage', stay: true }))} />
          </>
        ) : undefined
      }
    />
  );

  const editor = open && <RuleEditor key={open.rule?.id ?? 'new'} rule={open.rule} pipeline={pipeline} stage={stage} event={EVENT} onDone={() => setOpen(null)} />;
  const filing = str(onEnter.file_into);
  // A stage that files a task needs Linked work done: its last one stays while File into does.
  const linked = reqs.filter((x) => str(x.kind) === 'linked_done').length;
  const keepsLinked = (x: Req) => !!filing && str(x.kind) === 'linked_done' && linked === 1;
  // A skip and these gates cannot both be on a stage: the server refuses the pair, so the list says so first.
  const skipSet = !blocked && !!skip.trim();

  return (
    <div className="rr ps-moments sf">
      <Step icon={SKIP} name="Skip this stage when…" note="optional">
        {blocked ? (
          <>
            <p className="sf-locked" data-target={`skip:${stage}:locked`}>
              <Icon name="lock" />
              <span>{blocked}</span>
            </p>
            {/* A question it can no longer take is cleared here, so the same save retires the rule and is not refused. */}
            {editable && skip.trim() && (
              <button type="button" className="sf-add" data-target={`skip:${stage}:clear`} onClick={() => setSkip('')}>
                <Icon name="close" />
                <span>Clear skip rule</span>
              </button>
            )}
          </>
        ) : (
          <Field
            label="Skip this stage when…"
            labelHidden
            area
            value={skip}
            maxLength={RULE_TEXT_MAX}
            error={skip.length > RULE_TEXT_MAX ? TOO_LONG : undefined}
            placeholder="Describe in plain English when a task can skip this stage…"
            disabled={!editable}
            onValueChange={setSkip}
          />
        )}
        {(rules.length > 0 || editable) && (
          <div className="sf-also">
            <div className="sf-sub">
              {ENTER}
              <span>Also when a task enters</span>
              {editable && <IconButton icon="plus" label="Add rule" size="sm" quiet onClick={() => setOpen({})} />}
            </div>
            {rules.map(row)}
            {editor}
          </div>
        )}
      </Step>

      <Step icon={GATE} name="Hard gates">
        <div className="sf-chips">
          {Object.keys(onEnter).length > 0 && (
            <Chip label={enterWords(onEnter, pipelineName)} onRemove={editable ? () => change({ on_enter: {} }) : undefined} />
          )}
          {reqs.map((x, i) =>
            isCheck(x) ? null : (
              <Chip
                key={str(x.id) || `${i}:${leaveWords(x)}`}
                label={leaveWords(x)}
                lock={lockedReq(x)}
                onRemove={editable && !keepsLinked(x) ? () => change({ requirements: reqs.filter((_, j) => j !== i) }) : undefined}
              />
            ),
          )}
          {leave?.by_hand && <Chip label="OK from anyone" />}
          {!Object.keys(onEnter).length && !reqs.some((x) => !isCheck(x)) && !leave?.by_hand && <span className="sf-none">None. Most stages need none.</span>}
        </div>
        {editable && filing && linked === 1 && (
          <p className="sf-none" data-target={`gate:${stage}:linked`}>
            Linked work done stays while this stage files into {pipelineName(filing)}: remove File into first.
          </p>
        )}
        {editable && filing && (
          <div className="sf-file">
            <Select
              label="File into"
              options={[...pipelines.filter((x) => x.id !== pipeline).map((x) => ({ value: x.id, label: x.name })), ...(pipelines.some((x) => x.id === filing) ? [] : [{ value: filing, label: filing }])]}
              value={filing}
              onValueChange={(to) => change({ on_enter: { file_into: to } })}
            />
          </div>
        )}
        {editable && (
          <Menu
            align="start"
            trigger={
              <button type="button" className="sf-add" data-target={`gate:${stage}:add`}>
                <Icon name="plus" />
                <span>Add hard gate</span>
              </button>
            }
          >
            {GATES.map((g) => {
              const has = g.has(reqs, onEnter);
              const acts = g.key === 'queue' || g.key === 'file';
              const why = has
                ? 'Already on this stage'
                : acts && Object.keys(onEnter).length
                  ? 'A stage does one thing on enter'
                  : g.key === 'file' && !pipelines.some((x) => x.id !== pipeline)
                    ? 'No other pipeline to file into'
                    : skipSet
                      ? 'Clear Skip this stage when first'
                      : '';
              return <MenuItem key={g.key} label={g.label} sub={why || g.sub} disabled={!!why} onSelect={() => addGate(g.key)} />;
            })}
          </Menu>
        )}
      </Step>

      <Step icon={LEAVE} name="Ready to leave when…">
        <Field
          label="Ready to leave when…"
          labelHidden
          area
          value={rubric}
          maxLength={RULE_TEXT_MAX}
          error={rubric.length > RULE_TEXT_MAX && rubric !== savedRubric ? TOO_LONG : undefined}
          placeholder="Describe in plain English when a task is ready to leave this stage…"
          disabled={!editable}
          onValueChange={setRubric}
        />
        {extras.map((at, k) => {
          const label = extras.length > 1 ? `Another check ${k + 1}` : 'Another check';
          const text = rubricOf(reqs[at]);
          return (
            <div key={str(reqs[at]!.id) || `check:${at}`} className="sf-check">
              <Field
                label={label}
                area
                value={text}
                maxLength={RULE_TEXT_MAX}
                error={text.length > RULE_TEXT_MAX && text !== rubricOf((leave?.requirements ?? []).find((q) => str(q.id) && q.id === reqs[at]!.id)) ? TOO_LONG : undefined}
                disabled={!editable}
                onValueChange={(t) => setCheck(at, t)}
              />
              {editable && <IconButton icon="close" label={`Remove ${label}`} size="sm" quiet onClick={() => change({ requirements: reqs.filter((_, j) => j !== at) })} />}
            </div>
          );
        })}
        <Disclosure name="What the decision model reads">
          <div className="sf-reads">
            <p>It reads, for each task:</p>
            <ul>
              <li>the task’s title and description</li>
              <li>comments on the task that everyone who can read the task can read</li>
              <li>the titles of pages attached to it</li>
              <li>for each linked PR: its checks, the paths it changes, and labels from trusted reviewers, as Tico reads them from GitHub</li>
            </ul>
            <p>Tico checks these in code, so no wording gets past them:</p>
            <ul>
              <li>a PR that changes a protected path (workflows, code owners, migrations, permission files) always runs the stage</li>
              <li>a PR whose file list GitHub cut short always runs the stage</li>
              <li>private messages and direct messages are never shown to it</li>
            </ul>
          </div>
        </Disclosure>
      </Step>

      {onEdit && <TestDrawer pipeline={pipeline} stage={stage} skip={blocked ? '' : skip} check={rubric} unsaved={unsaved} />}
      {remove.node}
    </div>
  );
}

/** One step of the stage's flow: a node on the line, its name, and what it holds. */
function Step({ icon, name, note, children }: { icon: ReactNode; name: string; note?: string; children: ReactNode }) {
  const id = useId();
  return (
    <section className="sf-step" aria-labelledby={id}>
      <header className="sf-head">
        <i className="sf-node">{icon}</i>
        <h3 id={id}>{name}</h3>
        {note && <span className="sf-note">{note}</span>}
      </header>
      <div className="sf-body">{children}</div>
    </section>
  );
}

/** A hard gate: its name, a lock when nobody moves a task past it, and Remove while it can change. */
function Chip({ label, lock, onRemove }: { label: string; lock?: boolean; onRemove?: () => void }) {
  return (
    <span className={lock ? 'sf-chip is-locked' : 'sf-chip'} title={lock ? `${label}: nobody moves a task past it` : label}>
      {lock && <Icon name="lock" />}
      <span>{label}</span>
      {onRemove && (
        <button type="button" className="sf-x" aria-label={`Remove ${label}`} onClick={onRemove}>
          <Icon name="close" />
        </button>
      )}
    </span>
  );
}

/** A name that opens what it holds: folded until pressed. */
function Disclosure({ name, children }: { name: string; children: ReactNode }) {
  const [on, setOn] = useState(false);
  const id = useId();
  return (
    <div className="sf-disc">
      <button type="button" className="sf-fold" aria-expanded={on} aria-controls={id} onClick={() => setOn(!on)}>
        <Icon name="chevron" />
        <span>{name}</span>
      </button>
      <div id={id} hidden={!on}>
        {on && children}
      </div>
    </div>
  );
}

/** A test's state, with the rules it tested: an answer for other words is out of date. */
type Tried = { state: 'idle' } | { state: 'busy'; sig: string } | { state: 'done'; sig: string; answer: StagePreviewAnswer } | { state: 'failed'; sig: string; text: string };

const SKIP_WORDS = { skips: 'Skips', runs: 'Runs', vetoed: 'Vetoed' } as const;
const EXIT_WORDS = { ready: 'Ready', not_yet: 'Not yet' } as const;
const tasks = (n: number) => `${n} open ${n === 1 ? 'task' : 'tasks'}`;

/** Why a test could not run, in words: the Decide spend cap has its own. */
function failedWords(e: unknown): string {
  if (e instanceof ApiError && (e.status === 429 || e.code === 'spend_cap'))
    return 'The company has reached its decision model spend cap for now, so nothing was tested. Try again once the cap resets or an Admin raises it.';
  if (e instanceof ApiError && e.message) return `Couldn't test the rules: ${wireWords(e.message)}`;
  return "Couldn't test the rules. Try again.";
}

/**
 * Test on last 5 tasks: folded until pressed, then asks the server what the unsaved rules would do to the stage's most
 * recent tasks the person may read, each beside what the saved rules say, and warns when a save could move open tasks
 * at once. Nothing is saved.
 */
function TestDrawer({ pipeline, stage, skip, check, unsaved }: { pipeline: string; stage: string; skip: string; check: string; unsaved: boolean }) {
  const [on, setOn] = useState(false);
  const [tried, setTried] = useState<Tried>({ state: 'idle' });
  const asking = useRef<AbortController | null>(null);
  // Each test's number: only the newest one's answer is shown.
  const asked = useRef(0);
  const id = useId();
  const empty = !skip.trim() && !check.trim();
  const sig = JSON.stringify([skip, check, unsaved]);
  // An edit drops the test in flight, and so does leaving the page.
  useEffect(() => () => asking.current?.abort(), [sig]);
  const stale = tried.state !== 'idle' && tried.sig !== sig;

  const run = async () => {
    asking.current?.abort();
    if (empty) return setTried({ state: 'idle' });
    const ctl = new AbortController();
    asking.current = ctl;
    const mine = ++asked.current;
    const latest = () => mine === asked.current && !ctl.signal.aborted;
    setTried({ state: 'busy', sig });
    try {
      const answer = await previewStage(pipeline, stage, { skip, check }, ctl.signal);
      if (latest()) setTried({ state: 'done', sig, answer });
    } catch (e) {
      if (latest()) setTried({ state: 'failed', sig, text: failedWords(e) });
    }
  };
  const toggle = () => {
    const next = !on;
    setOn(next);
    if (next) void run();
    else asking.current?.abort();
  };

  return (
    <section className="sf-step sf-test" aria-label="Test on last 5 tasks">
      <header className="sf-head">
        <i className="sf-node">
          <Icon name="play" />
        </i>
        <button type="button" className="sf-try" aria-expanded={on} aria-controls={id} onClick={toggle} data-target={`stage:${stage}:test`}>
          <span>Test on last 5 tasks</span>
          <Icon name="chevdown" />
        </button>
      </header>
      <div id={id} className="sf-body sf-drawer" hidden={!on}>
        {on && (
          <>
            {empty && <p className="sf-none">Write when to skip this stage or when a task is ready to leave it, then test.</p>}
            {!empty && unsaved && <p className="sf-none">Save gate/order changes first to test skip eligibility against the new gates.</p>}
            {!empty && stale && <p className="sf-none">The rules changed since this test. Test again to see what they do now.</p>}
            {tried.state === 'busy' && !stale && (
              <p className="sf-none" role="status">
                Testing on recent tasks…
              </p>
            )}
            {tried.state === 'failed' && !stale && (
              <p className="sf-warn" role="alert">
                <Icon name="alert" />
                <span>{tried.text}</span>
              </p>
            )}
            {tried.state === 'done' && !stale && <Results answer={tried.answer} impact={!unsaved} />}
            {!empty && (tried.state !== 'busy' || stale) && (
              <div className="sf-again">
                <Button variant="quiet" onClick={() => void run()}>
                  Test again
                </Button>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

/** The test's answer: what a save could move at once (`impact`: left out while gates or order are unsaved, since it
    reads the saved ones), then each task. */
function Results({ answer, impact }: { answer: StagePreviewAnswer; impact: boolean }) {
  const { could_skip_now: skips, could_leave_now: leaves } = answer.open_impact;
  return (
    <>
      {impact && (skips > 0 || leaves > 0) && (
        <div className="sf-warn" role="note">
          <Icon name="alert" />
          <div>
            {skips > 0 && <p>{tasks(skips)} before this stage could skip it when you save.</p>}
            {leaves > 0 && <p>{`${tasks(leaves)} in this stage ${leaves === 1 ? 'has' : 'have'} every hard gate met and could leave when you save.`}</p>}
            <p className="sf-est">These are estimates: the decision model still asks about each task before it moves.</p>
          </div>
        </div>
      )}
      {answer.items.length === 0 ? (
        <p className="sf-none">No recent tasks you can read in this stage or the one before it.</p>
      ) : (
        <ul className="sf-rows">
          {answer.items.map((t) => {
            const skipWhy = t.veto_reason || t.skip_reason;
            const exitWhy = [t.exit_reason, ...t.failed_parts].filter(Boolean).join('; ');
            return (
              <li key={t.task_id} className="sf-row">
                <span className="sf-title">{t.title || t.task_id}</span>
                <span className="sf-verdicts">
                  {t.skip_result && (
                    <span className="sf-v">
                      <Pill flag={t.skip_result === 'skips'}>{SKIP_WORDS[t.skip_result]}</Pill>
                      {t.previous_skip_result && t.previous_skip_result !== t.skip_result && <span className="sf-was">was {SKIP_WORDS[t.previous_skip_result]}</span>}
                    </span>
                  )}
                  {t.exit_result && (
                    <span className="sf-v">
                      <Pill flag={t.exit_result === 'ready'}>{EXIT_WORDS[t.exit_result]}</Pill>
                      {t.previous_exit_result && t.previous_exit_result !== t.exit_result && <span className="sf-was">was {EXIT_WORDS[t.previous_exit_result]}</span>}
                    </span>
                  )}
                </span>
                {t.gates_met === false && <span className="sf-why">Hard gates not met yet</span>}
                {(skipWhy || exitWhy) && <span className="sf-why">{[skipWhy, exitWhy].filter(Boolean).join('. ')}</span>}
              </li>
            );
          })}
        </ul>
      )}
      {answer.truncated_or_capped && <p className="sf-none">Showing a capped sample — more tasks may exist.</p>}
    </>
  );
}

/** The one stage rule editor, under its moment, with this pipeline and stage preset; it stays on the page when it saves. */
function RuleEditor({ rule, pipeline, stage, event, onDone }: { rule?: StageRule; pipeline: string; stage: string; event: StageEvent; onDone: () => void }) {
  const form = useStageRuleForm({
    rule,
    preset: { pipeline, stage, event },
    onSaved: onDone,
    onCancel: onDone,
  });
  return (
    <div className="rule-new rr-form">
      {form.fields}
      <div className="rule-new-foot">{form.foot}</div>
    </div>
  );
}
