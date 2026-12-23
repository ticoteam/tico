import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { reasonIn, useAction } from '@/actions';
import { useIdentities } from '@/data/directory';
import {
  leaveWords,
  lockedReq,
  monitorsQuery,
  RULE_TEXT_MAX,
  skipBlocked,
  skipRuleOn,
  stageRulesQuery,
  wireWords,
  type SkipDraft,
  type StagePreviewWatchRuleDraft,
} from '@/features/routines/routing';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { Panel } from '@/kit/Panel';
import { useCards } from '@/kit/Popover';
import { Select, type SelectOption } from '@/kit/Select';
import { SkeletonRows } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib';
import { ReadFault } from '@/pagekinds';
import {
  applyWatchEdits,
  BlockHead,
  EMPTY_WATCH_EDITS,
  hasWatchEdits,
  MonitorList,
  StageLine,
  syncWatchRules,
  toPreviewWatchRule,
  watchDraftFromRule,
  type WatchDraft,
  type WatchEdits,
} from './MonitorList';
import {
  pipelineChanged,
  pipelineSettingsNow,
  pipelineSettingsQuery,
  pipelinesQuery,
  type Pipeline,
  type PipelineSettingsRecord,
  type StageDraft,
} from './queries';
import { mayChangeLine } from './many';
import { StagePreviewTray } from './StagePreviewTray';
import { MoreStageRules, useInlineStageRule } from './StageRules';

type Req = Record<string, unknown>;
type StageRow = StageDraft & { k: string };

const HAS_TASKS = 'stage_has_tasks';
const CHANGED = 'task_changed';
const RULE_CHANGED = 'rule_changed';
const TOO_LONG = `${RULE_TEXT_MAX} characters at most`;
const MAX_PREVIEW_WATCH_RULES = 20;
// The longest Goal a pipeline or a stage keeps, and so the longest an accepted note may grow it to (backend/pipeline_notes.py).
const GOAL_MAX = 4000;

const str = (v: unknown) => (typeof v === 'string' ? v.trim() : '');
const settingsOf = (q: Req) => (q.settings ?? {}) as Req;
const conditionOf = (q: Req) => (str(q.kind) === 'item' ? str(q.condition) : str(q.kind));
const peopleOnly = (q: Req) => (str(q.kind) === 'ok' || str(q.kind) === 'page') && str(q.who_oks) === 'people_only';
const isCheck = (q: Req) => str(q.kind) === 'check';
const rubricOf = (q: Req | undefined) => {
  const said = q ? settingsOf(q).rubric : '';
  return typeof said === 'string' ? said : '';
};
const trimmed = (q: Req) => (isCheck(q) ? { ...q, settings: { ...settingsOf(q), rubric: rubricOf(q).trim() } } : q);
const unwritten = (q: Req) => isCheck(q) && !rubricOf(q).trim();
const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
// Who a Human approval asks when the panel cannot name them: the task's own holder or assignee decides (waiting_on.person_for).
const ASKS_FALLS_TO = 'Asks the person this task falls to';
const gatesOf = (reqs: readonly Req[], on: Record<string, unknown>) => JSON.stringify([reqs.filter((q) => !isCheck(q)), on]);

const WHO_OKS_OPTIONS: readonly SelectOption[] = [
  { value: 'people_only', label: 'People only' },
  { value: 'people_with_exceptions', label: 'People (with exceptions)' },
  { value: 'none', label: 'No human approval needed' },
];

// All backend-supported conditions a task can meet to leave (`backend/task_requirements.py` KINDS).
// What a stage does as a task arrives is apart from them (ARRIVE_ACTIONS).
const MOVE_ON_GATES: readonly {
  key: string;
  label: string;
  sub: string;
  blocksSkip?: boolean;
  has?: (reqs: readonly Req[]) => boolean;
}[] = [
  { key: 'ok', label: 'Human approval', sub: ASKS_FALLS_TO, blocksSkip: true, has: (reqs) => reqs.some((q) => str(q.kind) === 'ok' && peopleOnly(q)) },
  { key: 'page', label: 'Page approval', sub: 'Requires an approved page (e.g. QA report, Spec)', blocksSkip: true },
  { key: 'owner_done', label: 'Owner says done', sub: 'Stage owner marks this stage done', has: (reqs) => reqs.some((q) => str(q.kind) === 'owner_done') },
  { key: 'pr_open', label: 'PR open', sub: 'At least one linked PR is open', has: (reqs) => reqs.some((q) => conditionOf(q) === 'pr_open') },
  { key: 'checks_pass', label: 'Checks pass', sub: 'Required CI checks pass on linked PRs', has: (reqs) => reqs.some((q) => conditionOf(q) === 'checks_pass') },
  { key: 'pr_merged', label: 'PR merged', sub: 'Every linked PR is merged', blocksSkip: true, has: (reqs) => reqs.some((q) => conditionOf(q) === 'pr_merged') },
  { key: 'in_release', label: 'In a release', sub: 'Every linked PR shipped in a release', blocksSkip: true, has: (reqs) => reqs.some((q) => conditionOf(q) === 'in_release') },
  { key: 'linked_done', label: 'Linked work done', sub: 'Every task filed from this stage is done', has: (reqs) => reqs.some((q) => str(q.kind) === 'linked_done') },
  { key: 'related_input', label: 'Related input', sub: 'Asks relevant teammates for one round of comments', has: (reqs) => reqs.some((q) => str(q.kind) === 'related_input') },
  { key: 'check', label: 'Decision model check', sub: 'Plain-English check evaluated before leaving', has: (reqs) => reqs.some((q) => isCheck(q) && !!rubricOf(q).trim()) },
];

const EDITABLE_REQ_KINDS = new Set(['page', 'ok', 'related_input']);
const isEditableReq = (q: Req) => EDITABLE_REQ_KINDS.has(str(q.kind)) || conditionOf(q) === 'in_release';

function reqSummary(q: Req, actorName: (id: string) => string): string {
  const kind = str(q.kind);
  const s = settingsOf(q);
  const parts: string[] = [];
  if (kind === 'page') {
    const who = str(q.who_oks);
    if (who === 'people_only') parts.push('People only');
    else if (who === 'people_with_exceptions') parts.push('People (exceptions ok)');
    else parts.push('No human approval');
    if (Array.isArray(q.person_ids) && q.person_ids.length > 0) {
      parts.push(q.person_ids.map((id) => actorName(String(id))).join(', '));
    } else if (str(q.person_id)) {
      parts.push(actorName(str(q.person_id)));
    }
    if (s.at_head) parts.push('Newest commit');
    if (s.with_release) parts.push('With release');
    if (str(s.rubric)) parts.push('Checked by model');
  } else if (kind === 'ok') {
    if (Array.isArray(q.person_ids) && q.person_ids.length > 0) {
      parts.push(q.person_ids.map((id) => actorName(String(id))).join(', '));
    } else if (str(q.person_id)) {
      parts.push(actorName(str(q.person_id)));
    }
    const who = str(q.who_oks);
    if (who === 'people_only') parts.push('People only');
    else if (who === 'people_with_exceptions') parts.push('People (exceptions ok)');
  } else if (kind === 'related_input') {
    if (typeof s.most === 'number') parts.push(`Up to ${s.most}`);
    if (typeof s.wait_hours === 'number') parts.push(`${s.wait_hours}h wait`);
  } else if (conditionOf(q) === 'in_release') {
    if (str(s.release_repo)) parts.push(str(s.release_repo));
    if (s.prereleases === false) parts.push('Full releases only');
  }
  return parts.join(' · ');
}

// What a stage does as a task arrives: one at most.
const ARRIVE_ACTIONS: readonly { key: 'queue' | 'file'; label: string; sub: string }[] = [
  { key: 'queue', label: 'Queue PRs', sub: 'Queues the linked PRs to merge' },
  { key: 'file', label: 'File into…', sub: 'Files a linked task into another pipeline' },
];

function enterWords(on: Record<string, unknown>, pipelineName: (id: string) => string): string {
  if (str(on.act) === 'github.queue') return 'Queue PRs';
  if (str(on.file_into)) return `File into ${pipelineName(str(on.file_into))}`;
  return 'Acts on enter';
}

/** A stage's pick as the record holds it, without what only the server says (`families`). */
function pickOf(stage: object): Record<string, unknown> {
  const pick = (stage as { pick?: unknown }).pick;
  if (!pick || typeof pick !== 'object') return {};
  const { families: _families, ...kept } = pick as Record<string, unknown>;
  return kept;
}

/** The agents a stage's group picks from. */
function groupOf(stage: object): string[] {
  const bots = pickOf(stage).bots;
  return Array.isArray(bots) ? bots.filter((b): b is string => typeof b === 'string') : [];
}

/** Rebase stage requirements and on_enter edits onto someone else's newer pipeline record (Save mine). */
function rebase(mine: StageRow[], base: PipelineSettingsRecord, theirs: PipelineSettingsRecord): { rows: StageRow[]; both: string[] } {
  const both: string[] = [];
  const rows = mine.map((r) => {
    const was = r.id ? base.stages.find((st) => st.id === r.id) : undefined;
    const now = r.id ? theirs.stages.find((st) => st.id === r.id) : undefined;
    if (!was || !now) return r;
    const where = r.name.trim() || was.name;
    let next: StageRow = r;
    if (r.on_enter) {
      const mineChanged = !same(r.on_enter, was.on_enter ?? {});
      const theirsChanged = !same(now.on_enter ?? {}, was.on_enter ?? {});
      if (mineChanged && theirsChanged && !same(r.on_enter, now.on_enter ?? {})) both.push(`what ${where} does on enter`);
      if (!mineChanged || theirsChanged) next = { ...next, on_enter: undefined };
    }
    if (!r.requirements) return next;
    const id = (q: Req) => (typeof q.id === 'string' ? q.id : '');
    const baseBy = new Map((was.requirements ?? []).filter(id).map((q) => [id(q), q as Req]));
    const written = r.requirements.filter((q) => !unwritten(q));
    const mineBy = new Map(written.filter(id).map((q) => [id(q), q]));
    const out: Req[] = [];
    for (const t of (now.requirements ?? []) as Req[]) {
      const b = baseBy.get(id(t));
      const m = mineBy.get(id(t));
      if (!b || (m && same(m, b))) out.push(t);
      else if (m && (same(t, b) || same(t, m))) out.push(m);
      else if (!m && same(t, b)) continue;
      else {
        both.push(`${leaveWords(b)} on ${where}`);
        out.push(t);
      }
    }
    for (const [key, b] of baseBy) {
      const m = mineBy.get(key);
      if (m && !same(m, b) && !(now.requirements ?? []).some((t) => id(t as Req) === key)) both.push(`${leaveWords(b)} on ${where}`);
    }
    const strip = ({ id: _id, ...rest }: Req) => rest;
    for (const m of written) {
      if (id(m) && baseBy.has(id(m))) continue;
      if (!out.some((t) => same(strip(t), strip(m)))) out.push(m);
    }
    return { ...next, requirements: out };
  });
  const baseIds = new Set(base.stages.map((st) => st.id));
  const mineIds = new Set(mine.map((r) => r.id).filter(Boolean));
  for (const t of theirs.stages) {
    if (!baseIds.has(t.id) && !mineIds.has(t.id)) {
      rows.push({
        id: t.id,
        name: t.name,
        side: t.side,
        purpose: t.purpose ?? '',
        owner: t.owner ?? null,
        k: t.id,
      });
    }
  }
  return { rows, both };
}

export interface TasksEditorPanelProps {
  pipeline: string;
  p: Pipeline | undefined;
  pipes: readonly Pipeline[];
  panel: string;
  stageCounts?: ReadonlyMap<string, number>;
  fromPipeline: boolean;
  onOpenPipeline: () => void;
  onOpenStage: (stageId: string, pushed?: boolean) => void;
  onClose: () => void;
}

/** Renders the inline SidePanel (`Edit pipeline`, `New pipeline`, or `Edit stage`) right over `TasksPage`. */
export function TasksEditorPanel({
  pipeline,
  p,
  pipes,
  panel,
  stageCounts,
  fromPipeline,
  onOpenPipeline,
  onOpenStage,
  onClose,
}: TasksEditorPanelProps) {
  if (panel === 'new-pipeline') {
    return (
      <PipelineEditorPanel
        key="new-pipeline"
        p={undefined}
        fresh
        stageCounts={stageCounts}
        onOpenStage={(sid) => onOpenStage(sid, true)}
        onClose={onClose}
      />
    );
  }
  if (panel === 'pipeline') {
    return (
      <PipelineEditorPanel
        key={`pipeline:${pipeline}`}
        p={p}
        fresh={false}
        stageCounts={stageCounts}
        onOpenStage={(sid) => onOpenStage(sid, true)}
        onClose={onClose}
      />
    );
  }
  if (panel.startsWith('stage:')) {
    const stageId = panel.slice('stage:'.length);
    return (
      <StageEditorPanel
        key={`stage:${pipeline}:${stageId}`}
        pipeline={pipeline}
        stageId={stageId}
        p={p}
        pipes={pipes}
        onBack={fromPipeline ? onOpenPipeline : undefined}
        onOpenPipeline={onOpenPipeline}
        onClose={onClose}
      />
    );
  }
  return null;
}

/* ================================================================ Edit / New Pipeline SidePanel */

interface PipeFacts {
  name: string;
  goal: string;
  manager: string;
  prefix: string;
}

interface PipeDraft {
  facts: PipeFacts;
  rows: StageRow[];
}

const BLANK_PIPE: PipeDraft = {
  facts: { name: '', goal: '', manager: '', prefix: '' },
  rows: [],
};

function pipeDraftOf(rec: PipelineSettingsRecord): PipeDraft {
  const txt = (v: unknown) => (typeof v === 'string' ? v : '');
  return {
    facts: {
      name: rec.name,
      goal: txt(rec.goal),
      manager: txt(rec.manager_id),
      prefix: txt(rec.prefix),
    },
    rows: rec.stages.map((s) => ({
      id: s.id,
      name: s.name,
      side: s.side,
      purpose: s.purpose ?? '',
      owner: s.owner ?? null,
      k: s.id,
    })),
  };
}

const noData = () => null;

/** Whether a pipeline's settings are still on their way: false where there is no such pipeline, whose are never read. */
function useReading(p: Pipeline | undefined, isPending: boolean): boolean {
  const { isPending: listing } = useQuery({ ...pipelinesQuery, select: noData });
  return isPending && (listing || !!p);
}

function PipelineEditorPanel({
  p,
  fresh,
  stageCounts,
  onOpenStage,
  onClose,
}: {
  p: Pipeline | undefined;
  fresh: boolean;
  stageCounts?: ReadonlyMap<string, number>;
  onOpenStage: (stageId: string) => void;
  onClose: () => void;
}) {
  const rec = useQuery({ ...pipelineSettingsQuery(p?.id ?? ''), enabled: !!p && !fresh });
  const reading = useReading(p, rec.isPending);
  const actors = useIdentities()?.actors ?? [];
  const save = useAction('tasks.savePipeline');
  const create = useAction('tasks.createPipeline');
  const cards = useCards();

  const [draft, setDraft] = useState<PipeDraft | null>(null);
  const [base, setBase] = useState<PipelineSettingsRecord | null>(null);
  const [held, setHeld] = useState<{ text: string; move: boolean } | null>(null);
  const [moveDest, setMoveDest] = useState('');
  const [clash, setClash] = useState<{ theirs: PipelineSettingsRecord; changed: string[]; both?: string[] } | null>(null);
  const [confirmLeave, setConfirmLeave] = useState<(() => void) | null>(null);
  const [prefixOpen, setPrefixOpen] = useState(false);

  const shown: PipeDraft | null = draft ?? (fresh ? BLANK_PIPE : rec.data ? pipeDraftOf(rec.data) : null);
  const busy = save.pending || create.pending;
  const mayEdit = fresh || rec.data?.may_change === true;
  const locked = !mayEdit || busy;

  const isDirty = !!draft;

  const guard = (next: () => void) => {
    if (isDirty) setConfirmLeave(() => next);
    else next();
  };

  const change = (next: PipeDraft) => {
    if (locked) return;
    setHeld(null);
    if (!draft && rec.data) setBase(rec.data);
    setDraft(next);
  };
  const fact = (patch: Partial<PipeFacts>) => shown && change({ ...shown, facts: { ...shown.facts, ...patch } });
  const rowsTo = (rows: StageRow[]) => shown && change({ ...shown, rows });
  const firstNotSide = (rows: StageRow[]) => rows.map((x, j) => (j === 0 ? { ...x, side: false } : x));
  const swap = (i: number, j: number) => {
    if (!shown || j < 0 || j >= shown.rows.length) return;
    const next = [...shown.rows];
    [next[i], next[j]] = [next[j]!, next[i]!];
    rowsTo(firstNotSide(next));
  };

  const rows = shown?.rows ?? [];
  const savedRows = rows.filter((r) => r.id);
  const defaultKeep = rows.find((r) => r.id && !r.side) ?? savedRows[0];
  const chosenKeep = (moveDest && savedRows.some((r) => r.id === moveDest) ? moveDest : defaultKeep?.id) ?? '';

  // Who manages a board is the company's owner's and Admins' to choose (pipeline_settings.MANAGER_ADMINS_ONLY).
  const mayChoose = fresh || rec.data?.may_choose_manager === true;
  const named = !!shown && !!shown.facts.name.trim();
  const ready = isDirty && named && rows.length > 0 && rows.every((r) => r.name.trim()) && !clash && mayEdit;

  const agents = actors.filter((a) => a.kind === 'agent');
  const people = actors.filter((a) => a.kind === 'person');
  const nameOf = (id: string | null | undefined) => (id ? (actors.find((a) => a.id === id)?.name ?? id) : '');
  const whoLine = mayChangeLine(nameOf(p?.manager));

  const choice = (list: { id: string; name: string }[], none: string, on: string): SelectOption[] => {
    const out = [{ value: '', label: none }, ...list.map((a) => ({ value: a.id, label: a.name }))];
    return on && !out.some((o) => o.value === on) ? [...out, { value: on, label: on }] : out;
  };

  const send = async ({
    moveTo,
    version,
    stored,
    from = shown,
  }: {
    moveTo?: { pipeline: string; stage: string };
    version?: number;
    stored?: PipelineSettingsRecord;
    from?: PipeDraft | null;
  } = {}) => {
    if (!from) return;
    const { facts } = from;
    const stages = from.rows.map(({ id, name, side, purpose, owner, requirements, on_enter }) => ({
      ...(id ? { id } : {}),
      name: name.trim(),
      side,
      purpose: (purpose ?? '').trim(),
      owner: owner ?? null,
      ...(requirements ? { requirements: requirements.filter((q) => !unwritten(q)).map(trimmed) } : {}),
      ...(on_enter ? { on_enter } : {}),
    }));
    const fields = {
      name: facts.name.trim(),
      goal: facts.goal.trim(),
      manager_id: mayChoose ? facts.manager || null : ((stored ?? base ?? rec.data)?.manager_id ?? null),
      prefix: facts.prefix.trim() ? facts.prefix.trim().toUpperCase() : null,
    };

    if (fresh || !p) {
      // A new pipeline's prefix comes from its name (pipeline_settings.default_prefix): none is sent.
      const { prefix: _none, ...newFields } = fields;
      const made = await create.run({ ...newFields, stages });
      if (made.ok) {
        setDraft(null);
        toast({ text: `Created ${fields.name}` });
      } else {
        setHeld({ text: made.why ?? (made.error === 'not_allowed' ? 'Only Admins can make a pipeline' : "Couldn't make the pipeline"), move: false });
      }
      return;
    }

    if (isDirty || moveTo) {
      const seen = version ?? base?.settings_version ?? rec.data?.settings_version;
      const out = await save.run({
        pipeline: p.id,
        ...fields,
        stages,
        ...(seen != null ? { version: seen } : {}),
        ...(moveTo ? { move_to: moveTo } : {}),
      });
      if (!out.ok) {
        if (out.error === CHANGED && base) {
          try {
            const theirs = await pipelineSettingsNow(p.id);
            setClash({ theirs, changed: pipelineChanged(base, theirs) });
          } catch {
            setHeld({ text: "Couldn't read the pipeline again", move: false });
          }
        } else if (out.error === HAS_TASKS && chosenKeep) {
          const destName = savedRows.find((r) => r.id === chosenKeep)?.name ?? 'another stage';
          setHeld({ text: `A removed stage holds tasks. Move them to ${destName}?`, move: true });
        } else {
          setHeld({ text: wireWords(reasonIn(out) ?? (out.error === 'not_allowed' ? whoLine : "Couldn't save the pipeline")), move: false });
        }
        return;
      }
      // Primary settings save succeeded: clear draft/base before secondary rule writes so a retry never conflicts with itself.
      setDraft(null);
      setBase(null);
      setHeld(null);
    }

    setHeld(null);
    toast({ text: `Saved ${fields.name || p.name}` });
    onClose();
  };

  const loadTheirs = () => {
    setClash(null);
    setDraft(null);
    setBase(null);
  };

  const saveMine = () => {
    if (!clash || !shown) return;
    const { theirs } = clash;
    const { rows: mine, both } = rebase(shown.rows, base ?? theirs, theirs);
    if (both.length) return setClash({ ...clash, both });
    const baseFacts = pipeDraftOf(base ?? theirs).facts;
    const theirFacts = pipeDraftOf(theirs).facts;
    const mergedFacts: PipeFacts = {
      name: shown.facts.name !== baseFacts.name ? shown.facts.name : theirFacts.name,
      goal: shown.facts.goal !== baseFacts.goal ? shown.facts.goal : theirFacts.goal,
      manager: shown.facts.manager !== baseFacts.manager ? shown.facts.manager : theirFacts.manager,
      prefix: shown.facts.prefix !== baseFacts.prefix ? shown.facts.prefix : theirFacts.prefix,
    };
    const next = { ...shown, facts: mergedFacts, rows: mine };
    setBase(theirs);
    setClash(null);
    setDraft(next);
    void send({ version: theirs.settings_version, stored: theirs, from: next });
  };

  const addStage = () => rowsTo([...rows, { name: '', side: false, k: `new:${newId()}` }]);

  const title = fresh ? 'New pipeline' : (shown?.facts.name || p?.name || 'Pipeline');
  const doneName = rec.data?.done?.name ?? p?.done?.name ?? 'Done';

  let body: ReactNode;
  if (!fresh && !p) {
    body = (
      <section className="rail-sec">
        <p className="sf-none">No such pipeline.</p>
      </section>
    );
  } else if (!fresh && !rec.data) {
    body = (
      <section className="rail-sec">
        {rec.isError ? <ReadFault what="Pipeline" reads={[rec]} inline /> : <SkeletonRows />}
      </section>
    );
  } else if (shown) {
    body = (
      <>
        {confirmLeave && (
          <div className="sp-confirm" role="alertdialog" aria-label="Unsaved changes">
            <p>
              Leave <b>{shown.facts.name || 'this pipeline'}</b> with unsaved changes?
            </p>
            <div className="sp-confirm-acts">
              <Button variant="quiet" onClick={() => setConfirmLeave(null)}>
                Keep editing
              </Button>
              <Button
                onClick={() => {
                  const fn = confirmLeave;
                  setConfirmLeave(null);
                  setDraft(null);
                  fn();
                }}
              >
                Discard
              </Button>
            </div>
          </div>
        )}
        {!mayEdit && (
          <section className="rail-sec">
            <p className="sp-held">{whoLine}</p>
          </section>
        )}
        {clash && (
          <section className="rail-sec">
            <p className="sp-held" role="alert">
              Someone saved this pipeline while you had it open. They changed: {clash.changed.join(', ') || 'nothing shown here'}.
              {clash.both?.length ? ` You both changed ${clash.both.join(', ')}: Load theirs, then make your change again.` : ''}
            </p>
          </section>
        )}
        {held && (
          <section className="rail-sec">
            <p className="sp-held" role="alert">
              {held.text}
            </p>
            {held.move && savedRows.length > 0 && (
              <div className="sp-move-pick">
                <Select
                  label="Move to"
                  options={savedRows.map((r) => ({ value: r.id!, label: r.name || r.id! }))}
                  value={chosenKeep}
                  onValueChange={setMoveDest}
                />
              </div>
            )}
          </section>
        )}
        <section className="rail-sec">
          <div className="sp-pp-facts">
            <div className="sp-s4">
              <Field
                label="Name"
                value={shown.facts.name}
                onValueChange={(name) => fact({ name: name.slice(0, 80) })}
                disabled={locked}
                autoFocus={fresh}
              />
            </div>
            {prefixOpen && (
              <div className="sp-s2">
                <Field
                  label="Prefix"
                  value={shown.facts.prefix}
                  placeholder={(shown.facts.name || p?.name || '').trim().charAt(0).toUpperCase()}
                  disabled={locked}
                  autoFocus
                  onValueChange={(v) => fact({ prefix: v.replace(/[^A-Za-z]/g, '').slice(0, 2).toUpperCase() })}
                />
              </div>
            )}
            <div className="sp-full">
              <Field
                label="Goal"
                area
                value={shown.facts.goal}
                maxLength={GOAL_MAX}
                placeholder="What this pipeline is for and what the agent should know."
                onValueChange={(goal) => fact({ goal: goal.slice(0, GOAL_MAX) })}
                disabled={locked}
              />
            </div>
            <div className="sp-s3">
              <Select
                label="Manager"
                options={choice([...people, ...agents], 'Not set', shown.facts.manager)}
                value={shown.facts.manager}
                onValueChange={(manager) => fact({ manager })}
                disabled={!mayChoose || locked}
              />
            </div>
          </div>
        </section>

        <section className="rail-sec">
          <h3>Stages</h3>
          <div className="sp-stages">
            {rows.map((r, i) => {
              const isNew = !r.id;
              const n = r.id ? stageCounts?.get(r.id) : undefined;
              // One person or agent works it: their face stands in the node. The assignee, a group or nobody keep the dot.
              const worker = r.owner ? actors.find((a) => a.id === r.owner) : undefined;
              return (
                <div key={r.k} className={['sp-ps', r.side && 'is-side', isNew && 'is-new'].filter(Boolean).join(' ')}>
                  {worker ? (
                    <Avatar kind={worker.kind} name={worker.name} hue={worker.hue} className="sp-ps-av" />
                  ) : (
                    <i className="sp-ps-node" />
                  )}
                  <div
                    className="sp-ps-row"
                    role={isNew ? undefined : 'button'}
                    tabIndex={isNew ? undefined : 0}
                    title={isNew ? undefined : `Edit stage ${r.name}`}
                    data-target={r.id ? `stage-row:${r.id}` : undefined}
                    onClick={!isNew ? () => guard(() => onOpenStage(r.id!)) : undefined}
                    onKeyDown={
                      !isNew
                        ? (e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault();
                              guard(() => onOpenStage(r.id!));
                            }
                          }
                        : undefined
                    }
                  >
                    {isNew ? (
                      <input
                        className="sp-inl-input sp-ps-inl"
                        aria-label="New stage name"
                        placeholder="New stage"
                        value={r.name}
                        maxLength={80}
                        disabled={locked}
                        autoFocus
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => rowsTo(rows.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))}
                      />
                    ) : (
                      <>
                        <span className="sp-ps-name">{r.name}</span>
                        {n !== undefined && <span className="sp-ps-n">{n}</span>}
                        {r.side && <span className="sp-ps-sub">off flow</span>}
                      </>
                    )}
                    <span className="grow" />
                    {mayEdit && (
                      <span className="sp-ps-tools" onClick={(e) => e.stopPropagation()}>
                        <IconButton
                          icon="send"
                          label={`Move ${r.name || 'stage'} up`}
                          size="sm"
                          quiet
                          disabled={locked || i === 0}
                          onClick={() => swap(i, i - 1)}
                        />
                        <IconButton
                          icon="chevdown"
                          label={`Move ${r.name || 'stage'} down`}
                          size="sm"
                          quiet
                          disabled={locked || i === rows.length - 1}
                          onClick={() => swap(i, i + 1)}
                        />
                        {rows.length > 1 && (
                          <IconButton
                            icon="close"
                            label={isNew ? 'Remove new stage' : `Remove ${r.name}`}
                            size="sm"
                            quiet
                            disabled={locked}
                            onClick={() => rowsTo(firstNotSide(rows.filter((_, j) => j !== i)))}
                          />
                        )}
                      </span>
                    )}
                    {!isNew && (
                      <span className="sp-ps-go" aria-hidden="true">
                        <Icon name="chevron" />
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
            <div className="sp-ps is-done">
              <i className="sp-ps-node" />
              <div className="sp-ps-row">
                <span className="sp-ps-name">{doneName}</span>
                <span className="sp-ps-sub">where finished tasks go</span>
              </div>
            </div>
            {mayEdit && (
              <div className="sp-ps is-add">
                <i className="sp-ps-node">
                  <Icon name="plus" />
                </i>
                <button type="button" className="sp-ps-row" onClick={addStage} disabled={locked} data-target="pipeline:add-stage">
                  <span className="sp-ps-name">Add stage</span>
                </button>
              </div>
            )}
          </div>
        </section>

      </>
    );
  }

  const foot = (
    <div className="sp-foot-row">
      <span className="sp-say">{isDirty ? 'Unsaved changes' : ''}</span>
      <span className="grow" />
      {held?.move && chosenKeep && p && (
        <Button onClick={() => void send({ moveTo: { pipeline: p.id, stage: chosenKeep } })} disabled={busy}>
          Move tasks
        </Button>
      )}
      {clash ? (
        <>
          <Button onClick={loadTheirs}>Load theirs</Button>
          <Button variant="primary" onClick={saveMine} disabled={busy || !!clash.both?.length}>
            Save mine
          </Button>
        </>
      ) : (
        <>
          <Button variant="quiet" onClick={() => guard(onClose)} disabled={busy}>
            Cancel
          </Button>
          {(mayEdit || reading) && (
            <Button
              variant="primary"
              onClick={() => void send()}
              disabled={!mayEdit || !ready || busy}
              busy={busy}
              data-target="pipeline:save"
            >
              {fresh ? 'Create' : 'Save'}
            </Button>
          )}
        </>
      )}
    </div>
  );

  return (
    <Panel
      x={!cards}
      label={fresh ? 'New pipeline' : `Edit pipeline ${title}`}
      className="sp-pnl"
      onClose={() => guard(onClose)}
      foot={foot}
      actions={
        !fresh && mayEdit && shown ? (
          <Menu trigger={<IconButton icon="more" label="More, pipeline" quiet />}>
            <MenuItem
              label="Change prefix"
              sub={shown.facts.prefix ? `Its tasks are numbered ${shown.facts.prefix}-1, ${shown.facts.prefix}-2…` : 'Its tasks have no number yet'}
              onSelect={() => setPrefixOpen(true)}
            />
          </Menu>
        ) : undefined
      }
      head={
        <>
          {cards && (
            <button type="button" className="ib back pk-back" aria-label="Back" title="Back" onClick={() => guard(onClose)}>
              <Icon name="chevron" className="flip" />
            </button>
          )}
          <b data-target="pipeline:title" title={title}>
            {title}
          </b>
          <span className="sp-code">Pipeline</span>
        </>
      }
    >
      {body}
    </Panel>
  );
}

/* ================================================================ Edit Stage SidePanel */

interface StageEditState {
  name: string;
  owner: string | null;
  /** A group's agents (`bot:<id>`), Tico picking one as a task arrives: the stage's `pick.bots`. */
  group: string[];
  side: boolean;
  purpose: string;
  requirements: Req[];
  on_enter: Record<string, unknown>;
  skipOn: boolean;
  skip: SkipDraft;
}

function StageEditorPanel({
  pipeline,
  stageId,
  p,
  pipes,
  onBack,
  onOpenPipeline,
  onClose,
}: {
  pipeline: string;
  stageId: string;
  p: Pipeline | undefined;
  pipes: readonly Pipeline[];
  onBack?: () => void;
  onOpenPipeline: () => void;
  onClose: () => void;
}) {
  const rec = useQuery({ ...pipelineSettingsQuery(pipeline), enabled: !!p });
  const reading = useReading(p, rec.isPending);
  const skipRulesQ = useQuery({ ...stageRulesQuery('active'), enabled: !!p });
  const monitorsQ = useQuery({ ...monitorsQuery(`stage:${stageId}`), enabled: !!p });
  const actors = useIdentities()?.actors ?? [];
  const save = useAction('tasks.savePipeline');
  const qc = useQueryClient();
  const cards = useCards();

  const savedStage = rec.data?.stages?.find((s) => s.id === stageId);
  const stageRules = useInlineStageRule({
    p,
    stageId,
    stageName: savedStage?.name ?? '',
    onClose,
  });
  const allSkipRules = skipRulesQ.data?.items ?? [];
  const savedSkipRule = skipRuleOn(allSkipRules, pipeline, stageId);

  const savedStageWatches: WatchDraft[] = (monitorsQ.data?.groups?.find((g) => g.level === 'stage')?.monitors ?? []).map(watchDraftFromRule);
  // A rule the Rules page keeps on the whole pipeline or company still acts here: the preview asks it too.
  const coveringWatches: WatchDraft[] = (monitorsQ.data?.groups ?? [])
    .filter((g) => g.level === 'pipeline' || g.level === 'company')
    .flatMap((g) => g.monitors.map(watchDraftFromRule));

  const [draft, setDraft] = useState<StageEditState | null>(null);
  const [base, setBase] = useState<PipelineSettingsRecord | null>(null);
  const [watchEdits, setWatchEdits] = useState<WatchEdits>(EMPTY_WATCH_EDITS);
  const [held, setHeld] = useState<string | null>(null);
  const [clash, setClash] = useState<{ theirs: PipelineSettingsRecord; changed: string[]; both?: string[] } | null>(null);
  const [confirmLeave, setConfirmLeave] = useState<(() => void) | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleteNeedsMove, setDeleteNeedsMove] = useState(false);
  const [deleteDest, setDeleteDest] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [savingExtra, setSavingExtra] = useState(false);
  const [skipEditing, setSkipEditing] = useState(false);
  const [editingReqIdx, setEditingReqIdx] = useState<number | null>(null);
  const [fileEditing, setFileEditing] = useState(false);
  // The File into picker takes focus when its pencil opens it, and gives it back to the pencil once a pipeline is chosen.
  const filePickRef = useRef<HTMLSpanElement>(null);
  const fileEditRef = useRef<HTMLButtonElement>(null);
  const fileFocus = useRef<'pick' | 'edit' | null>(null);
  useEffect(() => {
    const to = fileFocus.current;
    if (to === 'pick' && fileEditing) filePickRef.current?.querySelector<HTMLElement>('[role="combobox"]')?.focus();
    else if (to === 'edit' && !fileEditing) fileEditRef.current?.focus();
    else return;
    fileFocus.current = null;
  }, [fileEditing]);

  const makeInitial = (): StageEditState | null => {
    if (!savedStage) return null;
    const savedSkipText = savedSkipRule?.jev ?? '';
    return {
      name: savedStage.name,
      owner: savedStage.owner ?? null,
      group: groupOf(savedStage),
      side: savedStage.side,
      purpose: savedStage.purpose ?? '',
      requirements: [...((savedStage.requirements ?? []) as Req[])],
      on_enter: { ...((savedStage.on_enter ?? {}) as Record<string, unknown>) },
      skipOn: !!savedSkipText.trim(),
      skip: {
        text: savedSkipText,
        ruleId: savedSkipRule?.id ?? null,
        revision: savedSkipRule?.revision ?? null,
        was: savedSkipText,
      },
    };
  };

  const shown = draft ?? makeInitial();
  const watches = applyWatchEdits(savedStageWatches, watchEdits);
  const mayEdit = rec.data?.may_change === true;
  const busy = save.pending || refreshing || savingExtra;
  const locked = !mayEdit || busy;

  const stageDirty = !!draft;
  const watchesDirty = hasWatchEdits(watchEdits);
  const isDirty = stageDirty || watchesDirty;

  const guard = (next: () => void) => {
    if (isDirty) setConfirmLeave(() => next);
    else next();
  };

  const change = (patch: Partial<StageEditState>) => {
    if (locked || !shown) return;
    setHeld(null);
    if (!draft && rec.data) setBase(rec.data);
    setDraft({ ...shown, ...patch });
  };

  const pipelineName = (id: string) => pipes.find((x) => x.id === id)?.name ?? id;
  const stages = rec.data?.stages ?? [];
  const mainStages = stages.filter((s) => (s.id === stageId && shown ? !shown.side : !s.side));
  const mainIndex = mainStages.findIndex((s) => s.id === stageId);
  const isFirst = !shown?.side && mainIndex === 0;
  const isLast = !shown?.side && mainIndex >= 0 && mainIndex === mainStages.length - 1;
  const doneName = rec.data?.done?.name ?? p?.done?.name ?? 'Done';
  const nextName = shown?.side ? undefined : mainStages[mainIndex + 1]?.name ?? doneName;

  // Check if this stage precedes a github.queue stage on the main flow (locked No merge conflict chip)
  const queueIndex = mainStages.findIndex((s) => str((s.on_enter as Record<string, unknown> | undefined)?.act) === 'github.queue');
  const beforeQueue = !shown?.side && queueIndex > 0 && mainIndex > 0 && mainIndex < queueIndex;

  const reqs = shown?.requirements ?? [];
  const onEnter = shown?.on_enter ?? {};
  const checkAt = reqs.findIndex(isCheck);
  const rubric = rubricOf(reqs[checkAt]);
  const savedRubric = rubricOf((savedStage?.requirements as Req[] | undefined)?.find(isCheck));
  const extras = reqs.flatMap((x, i) => (isCheck(x) && i !== checkAt ? [i] : []));

  // Server supports skipping the last main stage to Done (backend/stage_skips.py); only skipBlocked prevents skipping.
  const blocked = shown
    ? skipBlocked({ name: shown.name, first: isFirst, on_enter: onEnter, requirements: reqs }, pipelineName)
    : '';

  const effectiveSkip = shown && !shown.side && !isFirst && !blocked && shown.skipOn ? shown.skip.text : '';
  const skipMissingRequired = !!shown && !shown.side && !isFirst && !blocked && shown.skipOn && !shown.skip.text.trim();
  const tooLong =
    effectiveSkip.length > RULE_TEXT_MAX ||
    reqs.some((q) => isCheck(q) && rubricOf(q).length > RULE_TEXT_MAX && rubricOf(q) !== savedRubric);

  const ready = isDirty && !!shown?.name.trim() && !skipMissingRequired && !tooLong && !clash && mayEdit;

  const setCheck = (at: number, text: string) =>
    change({ requirements: reqs.map((x, i) => (i === at ? { ...x, settings: { ...settingsOf(x), rubric: text } } : x)) });
  const setRubric = (text: string) => {
    if (checkAt >= 0) return setCheck(checkAt, text);
    if (text) change({ requirements: [...reqs, { kind: 'check', settings: { rubric: text } }] });
  };
  const setSkipText = (text: string) =>
    shown &&
    change({
      skip: { ...shown.skip, text },
    });

  const rubricBoxRef = useRef<HTMLDivElement>(null);
  const addGate = (key: string) => {
    if (!shown) return;
    if (key === 'check') {
      window.setTimeout(() => {
        const area = rubricBoxRef.current?.querySelector('textarea');
        if (area) {
          area.focus();
          area.scrollIntoView?.({ block: 'nearest' });
        }
      }, 0);
      return;
    }
    const nextIdx = reqs.length;
    if (key === 'ok') {
      change({ requirements: [...reqs, { kind: 'ok', who_oks: 'people_only' }] });
      return;
    }
    if (key === 'page') {
      change({ requirements: [...reqs, { kind: 'page', who_oks: 'people_only', settings: {} }] });
      setEditingReqIdx(nextIdx);
      return;
    }
    if (key === 'owner_done' || key === 'linked_done') {
      change({ requirements: [...reqs, { kind: key }] });
      return;
    }
    if (key === 'related_input') {
      change({ requirements: [...reqs, { kind: 'related_input', settings: {} }] });
      setEditingReqIdx(nextIdx);
      return;
    }
    change({ requirements: [...reqs, { kind: 'item', source: 'github', condition: key }] });
    if (key === 'in_release') setEditingReqIdx(nextIdx);
  };

  const updateReq = (idx: number, updater: (q: Req) => Req) => {
    change({ requirements: reqs.map((x, j) => (j === idx ? updater(x) : x)) });
  };

  const removeReq = (idx: number) => {
    change({ requirements: reqs.filter((_, j) => j !== idx) });
    setEditingReqIdx((cur) => (cur === null ? null : cur === idx ? null : cur > idx ? cur - 1 : cur));
  };
  const addAction = (key: 'queue' | 'file') => {
    if (!shown) return;
    if (key === 'queue') return change({ on_enter: { act: 'github.queue' } });
    const target = pipes.find((x) => x.id !== pipeline);
    if (!target) return;
    change({
      on_enter: { file_into: target.id },
      ...(reqs.some((x) => str(x.kind) === 'linked_done') ? {} : { requirements: [...reqs, { kind: 'linked_done' }] }),
    });
    setFileEditing(true);
  };

  const agents = actors.filter((a) => a.kind === 'agent');
  const people = actors.filter((a) => a.kind === 'person');
  const workedByChoices = (): SelectOption[] => {
    const on = shown?.owner ?? '';
    const lead: SelectOption[] = [{ value: 'assignee', label: "The task's assignee" }];
    // A side stage never picks from a group (pipeline_settings: "A side stage cannot pick from a bot pool").
    if (!shown?.side) lead.push({ value: 'pick', label: 'A group' });
    lead.push({ value: '', label: 'Manager assigns' });
    const rest = [...agents, ...people].map((a) => ({ value: a.id, label: a.name }));
    const all = [...lead, ...rest];
    return on && !all.some((o) => o.value === on) ? [...all, { value: on, label: on }] : all;
  };

  const actorName = (id: string) => actors.find((a) => a.id === id)?.name ?? id;
  const approverChoices: SelectOption[] = [
    { value: '', label: 'Whoever the task falls to' },
    ...people.map((a) => ({ value: a.id, label: a.name })),
  ];

  const ownerActor = actors.find((a) => a.id === shown?.owner);
  const managerActor = actors.find((a) => a.id === (rec.data?.manager_id ?? p?.manager));
  // A Human approval asks the person the task falls to (waiting_on.person_for): the stage's holder when that is a
  // person. Any other holder hands it on to the task's assignee, which only the task knows.
  const asks = ownerActor?.kind === 'person' ? `Asks ${ownerActor.name} in Needs you` : ASKS_FALLS_TO;

  const buildStagesPayload = (sourceRec: PipelineSettingsRecord, state: StageEditState) => {
    const skipQuestion = state.side || isFirst || blocked || !state.skipOn ? '' : state.skip.text.trim();
    const skipChanged = skipQuestion !== state.skip.was.trim();
    return sourceRec.stages.map((s) => {
      if (s.id !== stageId) {
        return {
          id: s.id,
          name: s.name,
          side: s.side,
          purpose: s.purpose ?? '',
          owner: s.owner ?? null,
        };
      }
      const nextReqs = state.requirements.filter((q) => !unwritten(q)).map(trimmed);
      // A group sends its agents only when they changed: left out, the stage keeps its pick and its settings.
      const groupChanged = !state.side && state.owner === 'pick' && !same(state.group, groupOf(s));
      const onEnterChanged = !same(state.on_enter, s.on_enter ?? {});
      const reqsChanged = !same(nextReqs, s.requirements ?? []);
      return {
        id: s.id,
        name: state.name.trim(),
        side: state.side,
        purpose: state.purpose.trim(),
        owner: state.side && state.owner === 'pick' ? null : state.owner,
        ...(groupChanged ? { pick: { ...pickOf(s), bots: state.group } } : {}),
        ...(reqsChanged ? { requirements: nextReqs } : {}),
        ...(onEnterChanged ? { on_enter: state.on_enter } : {}),
        ...(skipChanged
          ? {
              skip_rule: {
                question: skipQuestion,
                ...(state.skip.ruleId ? { rule_id: state.skip.ruleId, revision: state.skip.revision } : {}),
              },
            }
          : {}),
      };
    });
  };

  const ruleChanged = async (state: StageEditState) => {
    let rules = allSkipRules;
    setRefreshing(true);
    try {
      rules = (await qc.fetchQuery({ ...stageRulesQuery('active'), staleTime: 0 })).items;
    } catch {
      // keep existing rules
    } finally {
      setRefreshing(false);
    }
    const now = skipRuleOn(rules, pipeline, stageId);
    setDraft((cur) => {
      const target = cur ?? state;
      return {
        ...target,
        skip: { ...target.skip, ruleId: now?.id ?? null, revision: now?.revision ?? null, was: now?.jev ?? '' },
      };
    });
    setHeld('Someone changed Skip if since you read it. Yours is kept: Save again to put it over theirs, or Cancel to keep theirs.');
  };

  const send = async ({ version, stored, state = shown }: { version?: number; stored?: PipelineSettingsRecord; state?: StageEditState | null } = {}) => {
    const targetRec = stored ?? base ?? rec.data;
    if (!targetRec || !state) return;

    if (stageDirty) {
      const stagesPayload = buildStagesPayload(targetRec, state);
      const seen = version ?? targetRec.settings_version;
      const out = await save.run({
        pipeline,
        stages: stagesPayload,
        version: seen,
      });
      if (!out.ok) {
        if (out.error === CHANGED && base) {
          try {
            const theirs = await pipelineSettingsNow(pipeline);
            setClash({ theirs, changed: pipelineChanged(base, theirs) });
          } catch {
            setHeld("Couldn't read the pipeline again");
          }
        } else if (out.error?.startsWith(RULE_CHANGED)) {
          await ruleChanged(state);
        } else {
          setHeld(wireWords(reasonIn(out) ?? "Couldn't save the stage"));
        }
        return;
      }
      // Primary stage save succeeded: clear draft/base before secondary rule writes so a retry never conflicts with itself.
      setDraft(null);
      setBase(null);
      setHeld(null);
    }

    if (watchesDirty) {
      setSavingExtra(true);
      try {
        await syncWatchRules(
          `stage:${stageId}`,
          watchEdits,
          (update) => setWatchEdits(update),
          () => monitorsQ.refetch().then((r) => r.data?.groups?.find((g) => g.level === 'stage')?.monitors ?? []),
        );
      } catch (e) {
        setHeld(wireWords(e instanceof Error ? e.message : "Couldn't save When stuck"));
        return;
      } finally {
        setSavingExtra(false);
      }
    }

    setHeld(null);
    toast({ text: `Saved ${state.name.trim() || 'stage'}` });
  };

  const loadTheirs = () => {
    setClash(null);
    setDraft(null);
    setBase(null);
  };

  const saveMine = () => {
    if (!clash || !shown || !base) return;
    const { theirs } = clash;
    const baseStage = base.stages.find((s) => s.id === stageId);
    const theirsStage = theirs.stages.find((s) => s.id === stageId);
    const mineRows: StageRow[] = base.stages.map((s) =>
      s.id === stageId
        ? { id: s.id, k: s.id, name: shown.name, side: shown.side, purpose: shown.purpose, owner: shown.owner, requirements: shown.requirements, on_enter: shown.on_enter }
        : { id: s.id, k: s.id, name: s.name, side: s.side, purpose: s.purpose ?? '', owner: s.owner ?? null },
    );
    const { rows: rebased, both } = rebase(mineRows, base, theirs);
    if (both.length) return setClash({ ...clash, both });
    const updatedStage = rebased.find((r) => r.id === stageId);
    const theirsOnEnter = (theirsStage?.on_enter ?? {}) as Record<string, unknown>;
    const theirsReqs = (theirsStage?.requirements ?? []) as Req[];
    // Preserve teammate's concurrent changes on any field we did not edit ourselves.
    const nextState: StageEditState = {
      ...shown,
      name: baseStage && shown.name === baseStage.name && theirsStage ? theirsStage.name : shown.name,
      owner: baseStage && shown.owner === (baseStage.owner ?? null) && theirsStage ? (theirsStage.owner ?? null) : shown.owner,
      side: baseStage && shown.side === baseStage.side && theirsStage ? theirsStage.side : shown.side,
      purpose: baseStage && shown.purpose === (baseStage.purpose ?? '') && theirsStage ? (theirsStage.purpose ?? '') : shown.purpose,
      requirements: updatedStage?.requirements !== undefined ? (updatedStage.requirements as Req[]) : theirsReqs,
      on_enter: updatedStage?.on_enter !== undefined ? updatedStage.on_enter : theirsOnEnter,
    };
    setBase(theirs);
    setClash(null);
    setDraft(nextState);
    void send({ version: theirs.settings_version, stored: theirs, state: nextState });
  };

  const remainingStages = stages.filter((s) => s.id !== stageId);
  const stageIdx = stages.findIndex((s) => s.id === stageId);
  const defaultDeleteDest = remainingStages[Math.max(0, stageIdx - 1)]?.id ?? remainingStages[0]?.id ?? '';
  const chosenDeleteDest = deleteDest && remainingStages.some((s) => s.id === deleteDest) ? deleteDest : defaultDeleteDest;

  const deleteStage = async (withMove: boolean) => {
    const targetRec = base ?? rec.data;
    if (!targetRec || remainingStages.length === 0) return;
    const nextStages = remainingStages.map((s, idx) => ({
      id: s.id,
      name: s.name,
      side: idx === 0 ? false : s.side,
      purpose: s.purpose ?? '',
      owner: s.owner ?? null,
    }));
    const out = await save.run({
      pipeline,
      stages: nextStages,
      version: targetRec.settings_version,
      ...(withMove && chosenDeleteDest ? { move_to: { pipeline, stage: chosenDeleteDest } } : {}),
    });
    if (!out.ok) {
      if (out.error === HAS_TASKS && !withMove && remainingStages.length > 0) {
        // Server confirmed this stage holds tasks: ask the person where to move them before retrying.
        setDeleteNeedsMove(true);
        return;
      }
      setHeld(wireWords(reasonIn(out) ?? "Couldn't delete the stage"));
      setConfirmDelete(false);
      setDeleteNeedsMove(false);
      return;
    }
    setDraft(null);
    setConfirmDelete(false);
    setDeleteNeedsMove(false);
    toast({ text: `Deleted ${savedStage?.name ?? 'stage'}` });
    if (onBack) onBack();
    else onClose();
  };

  const posLabel = shown?.side
    ? 'Always skipped'
    : mainIndex >= 0
      ? `Stage ${mainIndex + 1} of ${mainStages.length}`
      : 'Stage';

  const filing = str(onEnter.file_into);
  const linkedCount = reqs.filter((x) => str(x.kind) === 'linked_done').length;
  const keepsLinked = (x: Req) => !!filing && str(x.kind) === 'linked_done' && linkedCount === 1;
  const skipSet = !blocked && !!effectiveSkip.trim();

  const exitTitle = shown?.side ? 'Goes back when' : isLast ? 'Done when' : 'Move on when';
  // A Skip if the stage acts on, and one it keeps but cannot carry (a gate forbids skipping): that one shows, off, to remove.
  const skipShown = !!shown && !shown.side && !isFirst && !blocked && shown.skipOn;
  const skipKept = !!shown && !shown.side && !isFirst && !!blocked && shown.skipOn && !!shown.skip.text.trim();
  const addSkip = () => {
    change({ side: false, skipOn: true });
    setSkipEditing(true);
  };
  const removeSkip = () => {
    change({ skipOn: false });
    setSkipEditing(false);
  };
  const removeAction = () => {
    change({ on_enter: {} });
    setFileEditing(false);
  };

  const unsavedGates =
    !!savedStage &&
    (shown?.side !== savedStage.side ||
      gatesOf(reqs, onEnter) !== gatesOf((savedStage.requirements ?? []) as Req[], (savedStage.on_enter ?? {}) as Record<string, unknown>));

  const previewWatchRules: StagePreviewWatchRuleDraft[] = [...watches, ...coveringWatches]
    .map(toPreviewWatchRule)
    .filter((r): r is StagePreviewWatchRuleDraft => r !== null)
    .slice(0, MAX_PREVIEW_WATCH_RULES);

  const handleClose = () => guard(onBack ?? onClose);

  let body: ReactNode;
  if (!rec.data) {
    body = (
      <section className="rail-sec">
        {rec.isError ? <ReadFault what="Stage" reads={[rec]} inline /> : <SkeletonRows />}
      </section>
    );
  } else if (!shown || !savedStage) {
    body = (
      <section className="rail-sec">
        <p className="sf-none">No such stage.</p>
      </section>
    );
  } else {
    body = (
      <>
        {confirmLeave && (
          <div className="sp-confirm" role="alertdialog" aria-label="Unsaved changes">
            <p>
              Leave <b>{shown.name || 'this stage'}</b> with unsaved changes?
            </p>
            <div className="sp-confirm-acts">
              <Button variant="quiet" onClick={() => setConfirmLeave(null)}>
                Keep editing
              </Button>
              <Button
                onClick={() => {
                  const fn = confirmLeave;
                  setConfirmLeave(null);
                  setDraft(null);
                  setWatchEdits(EMPTY_WATCH_EDITS);
                  fn();
                }}
              >
                Discard
              </Button>
            </div>
          </div>
        )}
        {confirmDelete && (
          <div className="sp-confirm" role="alertdialog" aria-label="Delete stage">
            {deleteNeedsMove ? (
              <>
                <p>
                  <b>{shown.name}</b> holds tasks. Choose where they move before deleting it.
                </p>
                {remainingStages.length > 0 && (
                  <Select
                    label="Move to"
                    options={remainingStages.map((s) => ({ value: s.id, label: s.name }))}
                    value={chosenDeleteDest}
                    onValueChange={setDeleteDest}
                  />
                )}
              </>
            ) : (
              <p>
                Delete <b>{shown.name}</b>?
              </p>
            )}
            <div className="sp-confirm-acts">
              <Button
                variant="quiet"
                onClick={() => {
                  setConfirmDelete(false);
                  setDeleteNeedsMove(false);
                }}
                disabled={busy}
              >
                Cancel
              </Button>
              <Button
                onClick={() => void deleteStage(deleteNeedsMove)}
                disabled={busy || remainingStages.length === 0}
                busy={busy}
              >
                {deleteNeedsMove ? 'Move tasks' : 'Delete stage'}
              </Button>
            </div>
          </div>
        )}
        {clash && (
          <section className="rail-sec">
            <p className="sp-held" role="alert">
              Someone saved this pipeline while you had it open. They changed: {clash.changed.join(', ') || 'nothing shown here'}.
              {clash.both?.length ? ` You both changed ${clash.both.join(', ')}: Load theirs, then make your change again.` : ''}
            </p>
          </section>
        )}
        {held && (
          <section className="rail-sec">
            <p className="sp-held" role="alert">
              {held}
            </p>
          </section>
        )}

        <section className="rail-sec sp-stk">
          <div className="sp-facts">
            <Select
              label="Worked by"
              options={workedByChoices()}
              value={shown.owner ?? ''}
              onValueChange={(owner) => change({ owner: owner || null })}
              disabled={locked}
            />
            {shown.owner === 'pick' && !shown.side && (
              <div className="sp-group" role="group" aria-label="The group's agents">
                {agents.map((a) => (
                  <Checkbox
                    key={a.id}
                    label={a.name}
                    checked={shown.group.includes(a.id)}
                    onCheckedChange={(on) => change({ group: on ? [...shown.group, a.id] : shown.group.filter((b) => b !== a.id) })}
                    disabled={locked}
                  />
                ))}
              </div>
            )}
          </div>

          <section className="sp-blk" aria-label="When a task arrives" data-target={`arrive:${stageId}`}>
            <BlockHead title="When a task arrives">
              {mayEdit && !busy && (
                <Menu
                  align="end"
                  trigger={
                    <IconButton icon="plus" label="Add to When a task arrives" size="sm" quiet className="sp-tb" data-target={`arrive:${stageId}:add`} />
                  }
                >
                  {!isFirst && (
                    <>
                      <MenuItem
                        label="Skip if…"
                        sub={shown.side ? 'Remove Always skip first' : skipShown ? 'Already on this stage' : blocked || undefined}
                        disabled={shown.side || skipShown || !!blocked}
                        onSelect={addSkip}
                      />
                      <MenuItem
                        label="Always skip"
                        sub={shown.side ? 'Already on this stage' : undefined}
                        disabled={shown.side}
                        onSelect={() => change({ side: true, owner: shown.owner === 'pick' ? null : shown.owner, skipOn: false })}
                      />
                    </>
                  )}
                  {ARRIVE_ACTIONS.map((a) => {
                    const why = shown.side
                      ? 'Remove Always skip first'
                      : Object.keys(onEnter).length
                        ? `Remove ${enterWords(onEnter, pipelineName)} first`
                        : a.key === 'file' && !pipes.some((x) => x.id !== pipeline)
                          ? 'No other pipeline to file into'
                          : skipSet
                            ? 'Remove Skip if first'
                            : '';
                    return <MenuItem key={a.key} label={a.label} sub={why || a.sub} disabled={!!why} onSelect={() => addAction(a.key)} />;
                  })}
                </Menu>
              )}
            </BlockHead>
            <div className="sp-box">
              <div className="sp-box-txt">
                <span className="sp-box-k" aria-hidden="true">
                  Share goal
                </span>
                <Field
                  label="Share goal"
                  labelHidden
                  area
                  value={shown.purpose}
                  maxLength={GOAL_MAX}
                  placeholder="What this stage is for and what the agent should know."
                  disabled={locked}
                  onValueChange={(purpose) => change({ purpose })}
                />
              </div>
              {shown.side && (
                <StageLine
                  what="Always skip"
                  title="Tasks only come here by hand and go back where they came from."
                  onRemove={mayEdit && !busy ? () => change({ side: false, skipOn: false }) : undefined}
                >
                  Always skip
                </StageLine>
              )}
              {skipShown &&
                (skipEditing || !shown.skip.text.trim()) &&
                mayEdit &&
                !busy ? (
                <div className="sp-ml-edit is-one">
                  <Field
                    label="Skip if"
                    area
                    value={shown.skip.text}
                    maxLength={RULE_TEXT_MAX}
                    error={shown.skip.text.length > RULE_TEXT_MAX ? TOO_LONG : skipMissingRequired ? 'Say when a task can skip' : undefined}
                    placeholder="When can a task skip this stage?"
                    autoFocus={skipEditing}
                    onValueChange={setSkipText}
                  />
                  <div className="sp-ml-acts">
                    <button type="button" className="sp-mini danger" onClick={removeSkip}>
                      Remove
                    </button>
                    <span className="grow" />
                    <button type="button" className="sp-mini" onClick={() => setSkipEditing(false)} disabled={!shown.skip.text.trim()}>
                      Done
                    </button>
                  </div>
                </div>
              ) : skipShown ? (
                <StageLine
                  what="Skip if"
                  target={`skip:${stageId}`}
                  onEdit={mayEdit && !busy ? () => setSkipEditing(true) : undefined}
                  onRemove={mayEdit && !busy ? removeSkip : undefined}
                >
                  <span className="sp-ln-w">Skip if</span> {shown.skip.text}
                </StageLine>
              ) : null}
              {skipKept && (
                <StageLine
                  what="Skip if"
                  off
                  title={blocked}
                  removeTarget={`skip:${stageId}:clear`}
                  onRemove={mayEdit && !busy ? () => change({ skipOn: false, skip: { ...shown.skip, text: '' } }) : undefined}
                >
                  <span className="sp-ln-w">Skip if</span> {shown.skip.text}
                </StageLine>
              )}
              {/* A side stage takes no action; one left from before stays here until removed, since saving refuses it. */}
              {Object.keys(onEnter).length > 0 &&
                (filing && fileEditing && mayEdit && !busy && !shown.side ? (
                  <div className="sp-ln">
                    <span className="sp-ln-t sp-file-select" ref={filePickRef}>
                      <Select
                        label="File into"
                        labelHidden
                        options={[
                          ...pipes.filter((x) => x.id !== pipeline).map((x) => ({ value: x.id, label: x.name })),
                          ...(pipes.some((x) => x.id === filing) ? [] : [{ value: filing, label: filing }]),
                        ]}
                        value={filing}
                        onValueChange={(to) => {
                          change({ on_enter: { file_into: to } });
                          fileFocus.current = 'edit';
                          setFileEditing(false);
                        }}
                      />
                    </span>
                    <IconButton icon="close" label={`Remove ${enterWords(onEnter, pipelineName)}`} size="sm" quiet className="sp-tb" onClick={removeAction} />
                  </div>
                ) : (
                  <StageLine
                    what={enterWords(onEnter, pipelineName)}
                    onEdit={
                      filing && mayEdit && !busy && !shown.side
                        ? () => {
                            fileFocus.current = 'pick';
                            setFileEditing(true);
                          }
                        : undefined
                    }
                    editRef={fileEditRef}
                    onRemove={mayEdit && !busy ? removeAction : undefined}
                  >
                    {enterWords(onEnter, pipelineName)}
                  </StageLine>
                ))}
            </div>
            {p && (
              <MoreStageRules
                p={p}
                stageId={stageId}
                group="entering"
                onEdit={!busy ? stageRules.edit : undefined}
                onRemove={!busy ? stageRules.drop : undefined}
              />
            )}
            {skipKept && (
              <p className="sp-tnote" data-target={`skip:${stageId}:locked`}>
                {blocked}
              </p>
            )}
          </section>

          <MonitorList
            extra={
              p && (
                <MoreStageRules
                  p={p}
                  stageId={stageId}
                  group="here"
                  onEdit={!busy ? stageRules.edit : undefined}
                  onRemove={!busy ? stageRules.drop : undefined}
                />
              )
            }
            saved={savedStageWatches}
            edits={watchEdits}
            loading={monitorsQ.isPending}
            editable={mayEdit && !busy}
            ownerName={ownerActor?.name}
            ownerIsAgent={ownerActor?.kind === 'agent'}
            managerName={managerActor?.name}
            managerIsAgent={managerActor?.kind === 'agent'}
            onChange={(next) => {
              setHeld(null);
              setWatchEdits(next);
            }}
          />

          <section className="sp-blk" aria-label={exitTitle}>
            <BlockHead title={exitTitle}>
              {mayEdit && !busy && (
                <Menu
                  align="end"
                  trigger={<IconButton icon="plus" label={`Add to ${exitTitle}`} size="sm" quiet className="sp-tb" data-target={`gate:${stageId}:add`} />}
                >
                  {MOVE_ON_GATES.map((g) => {
                    const why = g.has?.(reqs) ? 'Already on this stage' : g.blocksSkip && skipSet ? 'Remove Skip if first' : '';
                    const sub = g.key === 'ok' ? asks : g.sub;
                    return <MenuItem key={g.key} label={g.label} sub={why || sub} disabled={!!why} onSelect={() => addGate(g.key)} />;
                  })}
                </Menu>
              )}
            </BlockHead>
            <div className="sp-box">
              <div className="sp-box-txt" ref={rubricBoxRef}>
                <Field
                  label={exitTitle}
                  labelHidden
                  area
                  value={rubric}
                  maxLength={RULE_TEXT_MAX}
                  error={rubric.length > RULE_TEXT_MAX && rubric !== savedRubric ? TOO_LONG : undefined}
                  placeholder="Describe when a task is ready to leave…"
                  disabled={locked}
                  onValueChange={setRubric}
                />
              </div>
              {reqs.map((x, i) => {
                if (isCheck(x)) return null;
                const kind = str(x.kind);
                const editable = mayEdit && !busy && isEditableReq(x);
                const isEditing = editable && editingReqIdx === i;
                const s = settingsOf(x);
                const summary = reqSummary(x, actorName);
                if (isEditing && kind === 'page') {
                  const doc = str(s.document);
                  const whoOks = str(x.who_oks) || 'none';
                  const personId = str(x.person_id);
                  const personIds = Array.isArray(x.person_ids)
                    ? x.person_ids.map((id) => String(id)).filter(Boolean)
                    : [];
                  return (
                    <div key={str(x.id) || `edit-page:${i}`} className="sp-ml-edit" data-target={`gate:${stageId}:edit:${i}`}>
                      <span className="sp-ml-lab">Document</span>
                      <input
                        className="sp-inl-input"
                        aria-label="Document"
                        placeholder="Any page (agent chooses label)"
                        value={doc}
                        onChange={(e) => {
                          const nextDoc = e.target.value;
                          updateReq(i, (q) => {
                            const nextSettings = { ...settingsOf(q) };
                            if (nextDoc.trim()) nextSettings.document = nextDoc;
                            else delete nextSettings.document;
                            return { ...q, settings: nextSettings };
                          });
                        }}
                      />
                      <span className="sp-ml-lab">Label</span>
                      <input
                        className="sp-inl-input"
                        aria-label="Page requirement label"
                        placeholder={doc || 'Page name'}
                        value={typeof x.line === 'string' ? x.line : ''}
                        onChange={(e) => updateReq(i, (q) => ({ ...q, line: e.target.value }))}
                      />
                      <span className="sp-ml-lab">Approval</span>
                      <Select
                        label="Approval"
                        labelHidden
                        options={WHO_OKS_OPTIONS}
                        value={whoOks}
                        onValueChange={(nextWho) =>
                          updateReq(i, (q) => ({
                            ...q,
                            who_oks: nextWho,
                            ...(nextWho === 'none' ? { person_id: null, person_ids: null } : {}),
                          }))
                        }
                      />
                      {whoOks !== 'none' && (
                        <>
                          <span className="sp-ml-lab">Approver</span>
                          {personIds.length > 0 ? (
                            <div className="sp-ml-row">
                              {personIds.map((pid) => (
                                <button
                                  key={pid}
                                  type="button"
                                  className="sp-mini"
                                  aria-label={`Remove approver ${actorName(pid)}`}
                                  onClick={() =>
                                    updateReq(i, (q) => {
                                      const rest = (Array.isArray(q.person_ids) ? q.person_ids.map(String) : []).filter(
                                        (id) => id !== pid,
                                      );
                                      return { ...q, person_ids: rest.length > 0 ? rest : null };
                                    })
                                  }
                                >
                                  {actorName(pid)} ×
                                </button>
                              ))}
                              <Select
                                label="Add approver"
                                labelHidden
                                options={[
                                  { value: '', label: 'Add approver…' },
                                  ...approverChoices.filter((o) => o.value && !personIds.includes(o.value)),
                                ]}
                                value=""
                                onValueChange={(nextPerson) => {
                                  if (!nextPerson) return;
                                  updateReq(i, (q) => {
                                    const cur = Array.isArray(q.person_ids) ? q.person_ids.map(String) : [];
                                    return {
                                      ...q,
                                      person_ids: cur.includes(nextPerson) ? cur : [...cur, nextPerson],
                                    };
                                  });
                                }}
                              />
                            </div>
                          ) : (
                            <Select
                              label="Approver"
                              labelHidden
                              options={
                                personId && !approverChoices.some((o) => o.value === personId)
                                  ? [...approverChoices, { value: personId, label: actorName(personId) }]
                                  : approverChoices
                              }
                              value={personId}
                              onValueChange={(nextPerson) =>
                                updateReq(i, (q) => ({ ...q, person_id: nextPerson || null }))
                              }
                            />
                          )}
                        </>
                      )}
                      <span className="sp-ml-lab">Check</span>
                      <textarea
                        className="sp-inl-area"
                        aria-label="Page check rubric"
                        rows={2}
                        placeholder="What the decision model checks on this page (optional)"
                        value={typeof s.rubric === 'string' ? s.rubric : ''}
                        onChange={(e) =>
                          updateReq(i, (q) => {
                            const nextSettings = { ...settingsOf(q) };
                            if (e.target.value) nextSettings.rubric = e.target.value;
                            else delete nextSettings.rubric;
                            return { ...q, settings: nextSettings };
                          })
                        }
                      />
                      <span className="sp-ml-lab">Options</span>
                      <div className="sp-ml-row">
                        <Checkbox
                          label="Newest commit"
                          checked={!!s.at_head}
                          onCheckedChange={(on) =>
                            updateReq(i, (q) => {
                              const nextSettings = { ...settingsOf(q) };
                              if (on) nextSettings.at_head = true;
                              else delete nextSettings.at_head;
                              return { ...q, settings: nextSettings };
                            })
                          }
                        />
                        <Checkbox
                          label="With release"
                          checked={!!s.with_release}
                          onCheckedChange={(on) =>
                            updateReq(i, (q) => {
                              const nextSettings = { ...settingsOf(q) };
                              if (on) nextSettings.with_release = true;
                              else delete nextSettings.with_release;
                              return { ...q, settings: nextSettings };
                            })
                          }
                        />
                      </div>
                      <div className="sp-ml-acts">
                        <button type="button" className="sp-mini danger" onClick={() => removeReq(i)}>
                          Remove
                        </button>
                        <span className="grow" />
                        <button type="button" className="sp-mini" onClick={() => setEditingReqIdx(null)}>
                          Done
                        </button>
                      </div>
                    </div>
                  );
                }
                if (isEditing && kind === 'ok') {
                  const whoOks = str(x.who_oks) || 'people_only';
                  const personId = str(x.person_id);
                  const okWhoOptions: SelectOption[] = personId
                    ? [
                        { value: 'people_only', label: 'People only' },
                        { value: 'people_with_exceptions', label: 'People (with exceptions)' },
                        { value: 'none', label: 'Named approver only' },
                      ]
                    : [{ value: 'people_only', label: 'People only' }];
                  return (
                    <div key={str(x.id) || `edit-ok:${i}`} className="sp-ml-edit" data-target={`gate:${stageId}:edit:${i}`}>
                      <span className="sp-ml-lab">Label</span>
                      <input
                        className="sp-inl-input"
                        aria-label="Approval label"
                        placeholder="Human approval"
                        value={typeof x.line === 'string' ? x.line : ''}
                        onChange={(e) => updateReq(i, (q) => ({ ...q, line: e.target.value }))}
                      />
                      <span className="sp-ml-lab">Approver</span>
                      <Select
                        label="Approver"
                        labelHidden
                        options={
                          personId && !approverChoices.some((o) => o.value === personId)
                            ? [...approverChoices, { value: personId, label: actorName(personId) }]
                            : approverChoices
                        }
                        value={personId}
                        onValueChange={(nextPerson) =>
                          updateReq(i, (q) => ({
                            ...q,
                            person_id: nextPerson || null,
                            who_oks: !nextPerson && str(q.who_oks) !== 'people_only' ? 'people_only' : q.who_oks,
                          }))
                        }
                      />
                      <span className="sp-ml-lab">Approval</span>
                      <Select
                        label="Approval"
                        labelHidden
                        options={okWhoOptions}
                        value={whoOks}
                        onValueChange={(nextWho) => updateReq(i, (q) => ({ ...q, who_oks: nextWho }))}
                      />
                      <div className="sp-ml-acts">
                        <button type="button" className="sp-mini danger" onClick={() => removeReq(i)}>
                          Remove
                        </button>
                        <span className="grow" />
                        <button type="button" className="sp-mini" onClick={() => setEditingReqIdx(null)}>
                          Done
                        </button>
                      </div>
                    </div>
                  );
                }
                if (isEditing && conditionOf(x) === 'in_release') {
                  return (
                    <div key={str(x.id) || `edit-rel:${i}`} className="sp-ml-edit" data-target={`gate:${stageId}:edit:${i}`}>
                      <span className="sp-ml-lab">Release repo</span>
                      <input
                        className="sp-inl-input"
                        aria-label="Release repository"
                        placeholder="Same as PR (owner/repo)"
                        value={typeof s.release_repo === 'string' ? s.release_repo : ''}
                        onChange={(e) =>
                          updateReq(i, (q) => {
                            const nextSettings = { ...settingsOf(q) };
                            const repo = e.target.value.trim();
                            if (repo) nextSettings.release_repo = repo;
                            else delete nextSettings.release_repo;
                            return { ...q, settings: nextSettings };
                          })
                        }
                      />
                      <span className="sp-ml-lab">Pre-releases</span>
                      <div className="sp-ml-row">
                        <Checkbox
                          label="Include pre-releases"
                          checked={s.prereleases !== false}
                          onCheckedChange={(on) =>
                            updateReq(i, (q) => {
                              const nextSettings = { ...settingsOf(q) };
                              if (on) delete nextSettings.prereleases;
                              else nextSettings.prereleases = false;
                              return { ...q, settings: nextSettings };
                            })
                          }
                        />
                      </div>
                      <div className="sp-ml-acts">
                        <button type="button" className="sp-mini danger" onClick={() => removeReq(i)}>
                          Remove
                        </button>
                        <span className="grow" />
                        <button type="button" className="sp-mini" onClick={() => setEditingReqIdx(null)}>
                          Done
                        </button>
                      </div>
                    </div>
                  );
                }
                if (isEditing && kind === 'related_input') {
                  return (
                    <div key={str(x.id) || `edit-ri:${i}`} className="sp-ml-edit" data-target={`gate:${stageId}:edit:${i}`}>
                      <span className="sp-ml-lab">Label</span>
                      <input
                        className="sp-inl-input"
                        aria-label="Related input label"
                        placeholder="Related input"
                        value={typeof x.line === 'string' ? x.line : ''}
                        onChange={(e) => updateReq(i, (q) => ({ ...q, line: e.target.value }))}
                      />
                      <span className="sp-ml-lab">Limits</span>
                      <div className="sp-ml-row">
                        <span className="sp-ml-lab">Max teammates</span>
                        <input
                          type="number"
                          min={1}
                          max={5}
                          className="sp-inl-input sp-hrs"
                          aria-label="Max teammates"
                          placeholder="2"
                          value={typeof s.most === 'number' ? String(s.most) : ''}
                          onChange={(e) => {
                            const n = Number(e.target.value);
                            updateReq(i, (q) => {
                              const nextSettings = { ...settingsOf(q) };
                              if (e.target.value && Number.isFinite(n) && n >= 1) nextSettings.most = Math.min(5, Math.round(n));
                              else delete nextSettings.most;
                              return { ...q, settings: nextSettings };
                            });
                          }}
                        />
                        <span className="sp-ml-lab">Wait (h)</span>
                        <input
                          type="number"
                          min={0.5}
                          max={72}
                          step={0.5}
                          className="sp-inl-input sp-hrs"
                          aria-label="Wait hours"
                          placeholder="4"
                          value={typeof s.wait_hours === 'number' ? String(s.wait_hours) : ''}
                          onChange={(e) => {
                            const n = Number(e.target.value);
                            updateReq(i, (q) => {
                              const nextSettings = { ...settingsOf(q) };
                              if (e.target.value && Number.isFinite(n) && n > 0) nextSettings.wait_hours = Math.min(72, n);
                              else delete nextSettings.wait_hours;
                              return { ...q, settings: nextSettings };
                            });
                          }}
                        />
                      </div>
                      <div className="sp-ml-acts">
                        <button type="button" className="sp-mini danger" onClick={() => removeReq(i)}>
                          Remove
                        </button>
                        <span className="grow" />
                        <button type="button" className="sp-mini" onClick={() => setEditingReqIdx(null)}>
                          Done
                        </button>
                      </div>
                    </div>
                  );
                }
                return (
                  <StageLine
                    key={str(x.id) || `${i}:${leaveWords(x)}`}
                    what={leaveWords(x)}
                    title={
                      lockedReq(x)
                        ? `${leaveWords(x)} requires an Owner or Admin to move past it`
                        : kind === 'ok' && peopleOnly(x)
                          ? asks
                          : summary
                            ? `${leaveWords(x)} (${summary})`
                            : leaveWords(x)
                    }
                    locked={mayEdit && keepsLinked(x)}
                    onEdit={editable ? () => setEditingReqIdx(i) : undefined}
                    onRemove={mayEdit && !busy ? () => removeReq(i) : undefined}
                  >
                    <span className="sp-ln-w">and</span> {leaveWords(x)}
                    {summary && <span className="sp-ln-sub"> · {summary}</span>}
                  </StageLine>
                );
              })}
              {savedStage.by_hand && !shown.side && (
                <StageLine what="Moves on by hand">Moves on by hand</StageLine>
              )}
              {beforeQueue && (
                <StageLine what="No merge conflict" title="Tico reads this from GitHub: a conflicting PR goes back" locked>
                  <span className="sp-ln-w">and</span> No merge conflict
                </StageLine>
              )}
            </div>
            {extras.length > 0 && (
              <p className="sf-none" data-target={`check:${stageId}:extra`}>
                {extras.length === 1 ? 'One more check' : `${extras.length} more checks`} did not fit in this text:{' '}
                {extras.map((at) => rubricOf(reqs[at])).join(' · ')}. Move what still matters into it, then remove{' '}
                {extras.length === 1 ? 'it' : 'them'}.{' '}
                {mayEdit && !busy && (
                  <button type="button" className="sf-add" onClick={() => change({ requirements: reqs.filter((_, j) => !extras.includes(j)) })}>
                    <Icon name="close" />
                    <span>Remove {extras.length === 1 ? 'it' : 'them'}</span>
                  </button>
                )}
              </p>
            )}
            {mayEdit && filing && linkedCount === 1 && (
              <p className="sf-none" data-target={`gate:${stageId}:linked`}>
                Linked work done stays while this stage files into {pipelineName(filing)}: remove File into first.
              </p>
            )}
          </section>
        </section>
      </>
    );
  }

  const foot = (
    <div className="sp-foot-col">
      {shown && savedStage && mayEdit && (
        <StagePreviewTray
          pipeline={pipeline}
          stage={stageId}
          stageName={shown.name}
          nextName={nextName}
          ownerName={ownerActor?.name}
          managerName={managerActor?.name}
          skip={effectiveSkip}
          check={rubric}
          watchRules={previewWatchRules}
          unsaved={unsavedGates}
          isSide={savedStage.side || shown.side}
        />
      )}
      <div className="sp-foot-row">
        <span className="sp-say">{isDirty ? 'Unsaved changes' : ''}</span>
        <span className="grow" />
        {clash ? (
          <>
            <Button onClick={loadTheirs}>Load theirs</Button>
            <Button variant="primary" onClick={saveMine} disabled={busy || !!clash.both?.length}>
              Save mine
            </Button>
          </>
        ) : (
          <>
            <Button variant="quiet" onClick={handleClose} disabled={busy}>
              Cancel
            </Button>
            {(mayEdit || reading) && (
              <Button
                variant="primary"
                onClick={() => void send()}
                disabled={!mayEdit || !ready || busy}
                busy={busy}
                data-target="stage:save"
              >
                Save
              </Button>
            )}
          </>
        )}
      </div>
    </div>
  );

  if (stageRules.editor) return stageRules.editor;

  return (
    <Panel
      x={!cards}
      label={`Edit stage ${shown?.name ?? ''}`}
      className="sp-pnl"
      onClose={handleClose}
      foot={foot}
      actions={
        <Menu trigger={<IconButton icon="more" label="More, stage" quiet />}>
          <MenuItem icon="edit" label="Edit pipeline" onSelect={() => guard(onOpenPipeline)} />
          {mayEdit && remainingStages.length > 0 && (
            <>
              <MenuRule />
              <MenuItem
                label="Delete stage"
                onSelect={() => {
                  setDeleteNeedsMove(false);
                  setConfirmDelete(true);
                }}
              />
            </>
          )}
        </Menu>
      }
      head={
        <>
          {(onBack || cards) && (
            <button
              type="button"
              className="ib back pk-back"
              aria-label={onBack ? `Back to ${p?.name ?? 'pipeline'}` : 'Back'}
              title={onBack ? `Back to ${p?.name ?? 'pipeline'}` : 'Back'}
              onClick={handleClose}
            >
              <Icon name="chevron" className="flip" />
            </button>
          )}
          {shown ? (
            <input
              className="sp-ph-name"
              aria-label="Stage name"
              title="Rename"
              value={shown.name}
              placeholder="Untitled stage"
              maxLength={80}
              disabled={locked}
              onChange={(e) => change({ name: e.target.value })}
            />
          ) : (
            <b>Stage</b>
          )}
          <span className="sp-code">{posLabel}</span>
        </>
      }
    >
      {body}
      {stageRules.confirmNode}
    </Panel>
  );
}
