import { useQuery, useQueryClient, useSuspenseQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useState } from 'react';
import { reasonIn, useAction } from '@/actions';
import { useIdentities } from '@/data/directory';
import { leaveWords, RULE_TEXT_MAX, skipRuleOn, StageRules, stageRulesQuery, wireWords, type SkipDraft, type StageEdits } from '@/features/routines/exports';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { Select, type SelectOption } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { newId } from '@/lib';
import { Record as RecordPage, Section, type PageState } from '@/pagekinds';
import { Face } from './parts';
import { PipelineNotes } from './PipelineNotes';
import {
  factoryChoicesQuery,
  pipelineChanged,
  pipelinesQuery,
  pipelineSettingsNow,
  pipelineSettingsQuery,
  type PipelineSettingsRecord,
  type StageDraft,
} from './queries';
// Its own styles: opened at its address first, no other tasks page has brought them in.
import './tasks.css';

type Row = StageDraft & { k: string };

/** The pipeline's own facts as the fields hold them: '' for none. */
interface Facts {
  name: string;
  goal: string;
  manager: string;
  owner: string;
  factory: string;
  prefix: string;
  /** How many times, and for how many hours at most, a bot may snooze a task: '' for the server's default. */
  maxSnoozes: string;
  maxSnoozeHours: string;
}

interface Draft {
  facts: Facts;
  rows: Row[];
  /** Skip this stage when, by stage id: the question as edited ('' retires the saved rule) and the rule it was read
      as. Saved with the pipeline, in the same save. */
  skips: Record<string, SkipDraft>;
}

type Req = Record<string, unknown>;

const HAS_TASKS = 'stage_has_tasks';
const CHANGED = 'task_changed';
const RULE_CHANGED = 'rule_changed';
const NEW: Draft = { facts: { name: '', goal: '', manager: '', owner: '', factory: '', prefix: '', maxSnoozes: '', maxSnoozeHours: '' }, rows: [], skips: {} };
const MOST_SNOOZES = 100;
const LONGEST_SNOOZE_HOURS = 24 * 366;

/** A whole number above zero from a field, or null for none. */
const count = (v: string): number | null => (Number(v) > 0 ? Math.round(Number(v)) : null);
/** Whether a limit's field holds nothing or a whole number from 1 to `most` (backend/pipeline_settings.py). */
const fits = (v: string, most: number) => !v.trim() || (Number.isInteger(Number(v)) && Number(v) >= 1 && Number(v) <= most);
const rubricOf = (q: Req) => String((q.settings as Req | undefined)?.rubric ?? '');
/** A decision model check goes out with its question trimmed: one of only spaces is refused. */
const trimmed = (q: Req) => (q.kind === 'check' ? { ...q, settings: { ...((q.settings ?? {}) as Req), rubric: rubricOf(q).trim() } } : q);
/** A check left with no words is not sent: the editor keeps a cleared Ready to leave when in its place until Save. */
const unwritten = (q: Req) => q.kind === 'check' && !rubricOf(q).trim();
const same = (a: unknown, b: unknown) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);

/**
 * This editor's stage requirements put on someone else's newer record (Save mine): what it added, changed and removed,
 * by id, against the record it started from, so what they added stays. One both changed differently (or one changed
 * and the other removed) is named in `both`, and is not saved over.
 */
function rebase(mine: Row[], base: PipelineSettingsRecord, theirs: PipelineSettingsRecord): { rows: Row[]; both: string[] } {
  const both: string[] = [];
  const rows = mine.map((r) => {
    const was = r.id ? base.stages.find((st) => st.id === r.id) : undefined;
    const now = r.id ? theirs.stages.find((st) => st.id === r.id) : undefined;
    if (!was || !now) return r;
    const where = r.name.trim() || was.name;
    let next: Row = r;
    if (r.on_enter) {
      const mineChanged = !same(r.on_enter, was.on_enter ?? {});
      const theirsChanged = !same(now.on_enter ?? {}, was.on_enter ?? {});
      if (mineChanged && theirsChanged && !same(r.on_enter, now.on_enter ?? {})) both.push(`what ${where} does on enter`);
      if (!mineChanged || theirsChanged) next = { ...next, on_enter: undefined };
    }
    if (!r.requirements) return next;
    const id = (q: Req) => (typeof q.id === 'string' ? q.id : '');
    const baseBy = new Map((was.requirements ?? []).filter(id).map((q) => [id(q), q as Req]));
    // A check cleared here is removed by the save: it is a removal, so theirs removing it too is no clash.
    const written = r.requirements.filter((q) => !unwritten(q));
    const mineBy = new Map(written.filter(id).map((q) => [id(q), q]));
    const out: Req[] = [];
    for (const t of (now.requirements ?? []) as Req[]) {
      const b = baseBy.get(id(t));
      const m = mineBy.get(id(t));
      // Theirs alone, unchanged by this editor, or changed only here (or the same way by both): no clash.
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
      // The same gate added by both of them is added once.
      if (!out.some((t) => same(strip(t), strip(m)))) out.push(m);
    }
    return { ...next, requirements: out };
  });
  return { rows, both };
}

function draftOf(rec: PipelineSettingsRecord): Draft {
  const text = (v: unknown) => (typeof v === 'string' ? v : '');
  return {
    facts: {
      name: rec.name,
      goal: text(rec.goal),
      manager: text(rec.manager_id),
      owner: text(rec.owner_id),
      factory: text(rec.factory_id),
      prefix: text(rec.prefix),
      maxSnoozes: rec.max_snoozes ? String(rec.max_snoozes) : '',
      maxSnoozeHours: rec.max_snooze_hours ? String(rec.max_snooze_hours) : '',
    },
    rows: rec.stages.map((s) => ({ id: s.id, name: s.name, side: s.side, purpose: s.purpose ?? '', owner: s.owner ?? null, task_limit: s.task_limit ?? null, k: s.id })),
    skips: {},
  };
}

/** Who may change a pipeline, by name: its owner and its manager when it has them, and Admins. */
function mayChangeLine(owner: string, manager: string): string {
  const named = [owner && `${owner} (owner)`, manager && `${manager} (manager)`].filter(Boolean);
  return named.length ? `Only ${named.join(', ')} and Admins can change this board.` : 'Only Admins can change this board.';
}

/**
 * Edit pipeline, a page (`/tasks/<pipeline>/edit`; more.js pipeline, page-types: a Record that is mostly an editor):
 * the pipeline's Goal, Manager, Factory and Prefix in a row under the head, with how often and how long a bot may snooze
 * a task, then its stages in order. A stage opens under its row: its Goal, Owner and Limit, then (once saved) its rules in
 * one column: Skip this stage when, Hard gates, Ready to leave when, and Test on last 5 tasks. Each stage can be moved,
 * made a side stage or removed; Add stage, then Save: the record and each stage's Skip this stage when go together.
 * Removing a stage that holds tasks asks where they go. Someone else's save while it is open is said, with what they
 * changed: load theirs, or save these edits over it. `fresh` is New pipeline (`?new=1`): Name first, the same fields;
 * `pipeline` is then only where Back goes.
 */
export function PipelinePage({ pipeline, fresh }: { pipeline: string; fresh: boolean }) {
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const backPipe = pipes.find((x) => x.id === pipeline);
  const p = fresh ? undefined : backPipe;
  const rec = useQuery({ ...pipelineSettingsQuery(p?.id ?? ''), enabled: !!p });
  const router = useRouter();
  const edit = useAction('tasks.editPipeline');
  const onClose = () => (backPipe ? void edit.run({ pipeline, open: false }) : void router.navigate({ to: '/tasks' }));
  const factories = useQuery(factoryChoicesQuery).data;
  const actors = useIdentities()?.actors ?? [];
  const save = useAction('tasks.savePipeline');
  const create = useAction('tasks.createPipeline');
  const qc = useQueryClient();
  const skipRules = useQuery({ ...stageRulesQuery('active'), enabled: !!p }).data?.items ?? [];
  const [draft, setDraft] = useState<Draft | null>(null);
  /** The record the edits started from: its settings_version is what the save says it read. */
  const [base, setBase] = useState<PipelineSettingsRecord | null>(null);
  /** Why the last save was refused; `move` when moving the removed stages' tasks would let it through. */
  const [held, setHeld] = useState<{ text: string; move: boolean } | null>(null);
  /** Someone saved first: their record, what they changed, and what both of them changed (then Save mine waits). */
  const [clash, setClash] = useState<{ theirs: PipelineSettingsRecord; changed: string[]; both?: string[] } | null>(null);
  /** The stage that is open, by its row key. */
  const [open, setOpen] = useState<string | null>(null);
  const shown: Draft | null = draft ?? (p ? (rec.data ? draftOf(rec.data) : null) : NEW);
  const busy = save.pending || create.pending;
  // One the record says may not change the pipeline reads it, its stages' rules included, and changes nothing; a
  // listing that says otherwise is older than the record.
  const mayEdit = !p || rec.data?.may_change === true;
  // While a save is out nothing changes: an edit made then would be lost when it lands.
  /** The rules read again after a refused save: the draft stays as it is until they land. */
  const [refreshing, setRefreshing] = useState(false);
  const locked = !mayEdit || busy || refreshing;
  /** The record the edits started from, for what a stage had when it was opened. */
  const read = base ?? rec.data;

  const change = (next: Draft) => {
    if (locked) return;
    setHeld(null);
    if (!draft && rec.data) setBase(rec.data);
    setDraft(next);
  };
  const fact = (patch: Partial<Facts>) => shown && change({ ...shown, facts: { ...shown.facts, ...patch } });
  const rowsTo = (rows: Row[]) => shown && change({ ...shown, rows });
  const put = (i: number, patch: Partial<Row>) => shown && rowsTo(shown.rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  const firstNotSide = (rows: Row[]) => rows.map((x, j) => (j === 0 ? { ...x, side: false } : x));
  const swap = (i: number, j: number) => {
    if (!shown) return;
    const next = [...shown.rows];
    [next[i], next[j]] = [next[j]!, next[i]!];
    rowsTo(firstNotSide(next));
  };
  const rows = shown?.rows ?? [];
  /** A stage's rules as edited: its gates and check, what it does on enter, and its Skip this stage when. */
  const editStage = (i: number, sid: string, e: StageEdits) => {
    if (!shown) return;
    const next = shown.rows.map((r, j) => (j === i ? { ...r, ...(e.requirements ? { requirements: e.requirements } : {}), ...(e.on_enter ? { on_enter: e.on_enter } : {}) } : r));
    change({ ...shown, rows: next, skips: e.skip ? { ...shown.skips, [sid]: e.skip } : shown.skips });
  };
  /** A question or a check written past the server's limit; a saved check already longer may stay as it is. */
  const tooLong =
    Object.values(shown?.skips ?? {}).some((d) => d.text.length > RULE_TEXT_MAX) ||
    rows.some((r) => r.requirements?.some((q) => q.kind === 'check' && rubricOf(q).length > RULE_TEXT_MAX && !read?.stages.some((st) => st.requirements?.some((x) => same(x, q)))));
  const named = !!shown && (p ? true : !!shown.facts.name.trim());
  const limitsFit = !shown || (fits(shown.facts.maxSnoozes, MOST_SNOOZES) && fits(shown.facts.maxSnoozeHours, LONGEST_SNOOZE_HOURS));
  const ready = !!draft && named && rows.length > 0 && rows.every((r) => r.name.trim()) && !clash && limitsFit && mayEdit && !tooLong;
  // A test of a stage's rules reads the saved stages: one added, removed, moved or made a side stage is not there yet.
  const reshaped = !!read && !same(rows.map((r) => [r.id ?? null, r.side]), read.stages.map((st) => [st.id, st.side]));
  // A new task starts in the first main stage: it can never be skipped.
  const firstMain = rows.find((r) => !r.side)?.k;

  // A removed stage's tasks go to the first saved stage that stays.
  const keep = rows.find((r) => r.id && !r.side);
  const keepId = keep?.id;

  // Who owns the pipeline is the company's owner's and Admins' to choose; a new pipeline is made by one of them.
  const mayChoose = !p || rec.data?.may_choose_owner === true;
  /** Skip this stage when as the save sends it: only once its question changed, with the rule it was read as. */
  const skipOut = (d: SkipDraft | undefined) =>
    !d || d.text.trim() === d.was.trim() ? {} : { skip_rule: { question: d.text.trim(), ...(d.ruleId ? { rule_id: d.ruleId, revision: d.revision } : {}) } };
  const send = async ({ moveTo, version, stored, from = shown }: { moveTo?: { pipeline: string; stage: string }; version?: number; stored?: PipelineSettingsRecord; from?: Draft | null } = {}) => {
    if (!from) return;
    const { facts } = from;
    const stages = from.rows.map(({ id, name, side, purpose, owner, task_limit, requirements, on_enter }, i) => ({
      ...(id ? { id } : {}),
      name: name.trim(),
      side,
      purpose: (purpose ?? '').trim(),
      owner: owner ?? null,
      task_limit: side || i === 0 ? null : (task_limit ?? null),
      // Sent only once edited, so a stage left alone keeps what the record has (someone else's save included).
      ...(requirements ? { requirements: requirements.filter((q) => !unwritten(q)).map(trimmed) } : {}),
      ...(on_enter ? { on_enter } : {}),
      // Its Skip this stage when goes in the same save, so the gates and the rule change together or not at all.
      ...(id && !side ? skipOut(from.skips[id]) : {}),
    }));
    const fields = {
      goal: facts.goal.trim(),
      manager_id: facts.manager || null,
      // Only one who may choose the owner sends their pick; anyone else sends the owner of the record they save over.
      owner_id: mayChoose ? facts.owner || null : ((stored ?? base ?? rec.data)?.owner_id ?? null),
      factory_id: facts.factory || null,
      prefix: facts.prefix.trim() ? facts.prefix.trim().toUpperCase() : null,
      max_snoozes: count(facts.maxSnoozes),
      max_snooze_hours: count(facts.maxSnoozeHours),
    };
    if (!p) {
      const made = await create.run({ name: facts.name.trim(), ...fields, stages });
      if (made.ok) setDraft(null);
      else setHeld({ text: made.why ?? (made.error === 'not_allowed' ? 'Only Admins can make a pipeline' : "Couldn't make the pipeline"), move: false });
      return;
    }

    const seen = version ?? base?.settings_version ?? rec.data?.settings_version;
    const out = await save.run({ pipeline: p.id, ...fields, stages, ...(seen != null ? { version: seen } : {}), ...(moveTo ? { move_to: moveTo } : {}) });
    if (!out.ok) {
      // Nothing saved: the edits, the questions included, stay on screen.
      if (out.error === CHANGED && base) {
        try {
          const theirs = await pipelineSettingsNow(p.id);
          setClash({ theirs, changed: pipelineChanged(base, theirs) });
        } catch {
          setHeld({ text: "Couldn't read the pipeline again", move: false });
        }
      } else if (out.error?.startsWith(RULE_CHANGED)) await ruleChanged(from);
      else if (out.error === HAS_TASKS && keep) setHeld({ text: `A removed stage holds tasks. Move them to ${keep.name}?`, move: true });
      else setHeld({ text: wireWords(reasonIn(out) ?? (out.error === 'not_allowed' ? who : "Couldn't save the pipeline")), move: false });
      return;
    }
    setDraft(null);
    setBase(null);
    onClose();
  };

  /**
   * Someone changed a stage's Skip this stage when since it was read: the questions as written stay, now read against
   * the rules as they are, so Save again puts them over theirs and Cancel keeps theirs.
   */
  const ruleChanged = async (from: Draft) => {
    if (!p) return;
    let rules = skipRules;
    setRefreshing(true);
    try {
      rules = (await qc.fetchQuery({ ...stageRulesQuery('active'), staleTime: 0 })).items;
    } catch {
      // The rules as last read: Save again is refused once more until they can be read.
    } finally {
      setRefreshing(false);
    }
    // Each question is now read against the rule as it is, its words included: one changed back to what was first
    // read differs from theirs, so it is sent.
    const reread = (d: Draft): Draft => ({
      ...d,
      skips: Object.fromEntries(
        Object.entries(d.skips).map(([sid, k]) => {
          const now = skipRuleOn(rules, p.id, sid);
          return [sid, { ...k, ruleId: now?.id ?? null, revision: now?.revision ?? null, was: now?.jev ?? '' }];
        }),
      ),
    });
    setDraft((cur) => reread(cur ?? from));
    setHeld({ text: 'Someone changed Skip this stage when since you read it. Yours is kept: Save again to put it over theirs, or Cancel to keep theirs.', move: false });
  };

  /** Their record in place of these edits. */
  const loadTheirs = () => {
    setClash(null);
    setDraft(null);
    setBase(null);
  };
  /** These edits over theirs, at their version: each stage's gates as this editor changed them, on top of theirs. */
  const saveMine = () => {
    if (!clash || !shown) return;
    const { theirs } = clash;
    const { rows: mine, both } = rebase(shown.rows, base ?? theirs, theirs);
    if (both.length) return setClash({ ...clash, both });
    const next = { ...shown, rows: mine };
    setBase(theirs);
    setClash(null);
    setDraft(next);
    void send({ version: theirs.settings_version, stored: theirs, from: next });
  };

  const agents = actors.filter((a) => a.kind === 'agent');
  const people = actors.filter((a) => a.kind === 'person');
  const nameOf = (id: string | null | undefined) => (id ? (actors.find((a) => a.id === id)?.name ?? id) : '');
  const who = mayChangeLine(nameOf(p?.boardOwner), nameOf(p?.manager));
  const choice = (list: { id: string; name: string }[], none: string, on: string): SelectOption[] => {
    const out = [{ value: '', label: none }, ...list.map((a) => ({ value: a.id, label: a.name }))];
    // A saved value the list lacks stays chosen under its own id.
    return on && !out.some((o) => o.value === on) ? [...out, { value: on, label: on }] : out;
  };
  const ownerChoices = (r: Row): SelectOption[] => {
    const on = r.owner ?? '';
    const lead = [{ value: '', label: 'Not set' }, { value: 'assignee', label: "The task's assignee" }];
    // One of several (a pool of agents) is set in the old editor's place for it; here it stays as it is, or goes.
    if (on === 'pick') lead.push({ value: 'pick', label: 'One of several' });
    const rest = [...agents, ...people].map((a) => ({ value: a.id, label: a.name }));
    const all = [...lead, ...rest];
    return on && !all.some((o) => o.value === on) ? [...all, { value: on, label: on }] : all;
  };

  const addStage = () => rowsTo([...rows, { name: '', side: false, k: newId() }]);
  let state: PageState = 'ready';
  // A read again that fails later keeps the edits on screen: only a first read that fails is the page's fault.
  if (!fresh) {
    if (!p) state = 'empty';
    else if (!p.mayChange) state = 'no-access';
    else if (!rec.data) state = rec.isError ? 'fault' : 'loading';
  }

  const facts = shown?.facts;
  return (
    <RecordPage
      title={p?.name ?? 'New pipeline'}
      crumb={p ? 'Edit' : 'New pipeline'}
      crumbUp={backPipe ? { label: backPipe.name, to: `/tasks/${encodeURIComponent(backPipe.id)}` } : undefined}
      path={`/tasks/${encodeURIComponent(pipeline)}/edit`}
      className="pe-page"
      state={state}
      empty={{ title: 'No such pipeline', action: <Button onClick={onClose}>Go back</Button> }}
      noAccess={{ text: who, actions: <Button onClick={onClose}>Go back</Button> }}
      reads={[rec]}
      onBack={onClose}
      close
      actions={
        <>
          {held?.move && keepId && p && (
            <Button onClick={() => send({ moveTo: { pipeline: p.id, stage: keepId } })} disabled={busy}>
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
              <Button onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button variant="primary" onClick={() => send()} disabled={!ready || busy} busy={busy} data-target="pipeline:save">
                Save
              </Button>
            </>
          )}
        </>
      }
      facts={
        <>
          {clash && (
            <p className="pe-held" role="alert">
              Someone saved this pipeline while you had it open. They changed: {clash.changed.join(', ') || 'nothing shown here'}.
              {clash.both?.length ? ` You both changed ${clash.both.join(', ')}: Load theirs, then make your change again.` : ''}
            </p>
          )}
          {held && (
            <p className="pe-held" role="alert">
              {held.text}
            </p>
          )}
          {facts && (
            <div className="pe-facts">
              {!p && (
                <div className="w-pname">
                  <Field label="Name" value={facts.name} onValueChange={(name) => fact({ name: name.slice(0, 80) })} disabled={locked} autoFocus />
                </div>
              )}
              <div className="w-pgoal">
                <Field label="Goal" value={facts.goal} onValueChange={(goal) => fact({ goal: goal.slice(0, 300) })} disabled={locked} />
              </div>
              <div className="w-manager">
                <Select label="Manager" options={choice(agents, 'Not set', facts.manager)} value={facts.manager} onValueChange={(manager) => fact({ manager })} disabled={locked} />
              </div>
              <div className="w-owner">
                <Select
                  label="Owner"
                  options={choice([...people, ...agents], 'Not set', facts.owner)}
                  value={facts.owner}
                  onValueChange={(owner) => fact({ owner })}
                  disabled={!mayChoose || locked}
                />
              </div>
              {factories && (
                <Select label="Factory" options={choice(factories, 'None', facts.factory)} value={facts.factory} onValueChange={(factory) => fact({ factory })} disabled={locked} />
              )}
              <Field
                label="Prefix"
                value={facts.prefix}
                placeholder={(facts.name || p?.name || '').trim().charAt(0).toUpperCase()}
                disabled={locked}
                onValueChange={(v) => fact({ prefix: v.replace(/[^A-Za-z]/g, '').slice(0, 2).toUpperCase() })}
              />
              {/* How long a bot may hold a task back by snoozing it: a person's to set (backend/pipeline_settings.py). */}
              <div className="pe-snooze">
                <Field
                  label="Max snoozes"
                  type="number"
                  placeholder="Default"
                  value={facts.maxSnoozes}
                  error={fits(facts.maxSnoozes, MOST_SNOOZES) ? undefined : `From 1 to ${MOST_SNOOZES}`}
                  disabled={locked}
                  onValueChange={(v) => fact({ maxSnoozes: v.replace(/[^0-9]/g, '').slice(0, 3) })}
                />
                <Field
                  label="Max snooze hours"
                  type="number"
                  placeholder="No limit"
                  value={facts.maxSnoozeHours}
                  error={fits(facts.maxSnoozeHours, LONGEST_SNOOZE_HOURS) ? undefined : `From 1 to ${LONGEST_SNOOZE_HOURS}`}
                  disabled={locked}
                  onValueChange={(v) => fact({ maxSnoozeHours: v.replace(/[^0-9]/g, '').slice(0, 4) })}
                />
              </div>
            </div>
          )}
        </>
      }
      sections={
        shown && (
          <Section name="Stages" count={rows.length || undefined}>
            {p && <PipelineNotes pipeline={p.id} stage={null} mayChange={!!rec.data?.may_change} />}
            {rows.length === 0 ? (
              <Empty title="No stages yet">
                <Button icon="plus" onClick={addStage} disabled={locked}>
                  Add stage
                </Button>
              </Empty>
            ) : (
              <div className="pe-stages">
                {rows.map((r, i) => {
                  const isOpen = open === r.k;
                  // Rules belong to a saved work stage.
                  const rulesOf = r.id && !r.side ? r.id : null;
                  return (
                    <div key={r.k} className={['ps', r.side && 'is-side', isOpen && 'is-open'].filter(Boolean).join(' ')}>
                      <i className="ps-node" />
                      <div className="ps-in">
                        <div className="ps-row">
                          <Field label="Name" labelHidden value={r.name} onValueChange={(name) => put(i, { name })} disabled={locked} />
                          <button
                            type="button"
                            className="ps-chev"
                            aria-expanded={isOpen}
                            aria-label={`${rulesOf ? 'Rules' : 'Open'}, ${r.name || 'new stage'}`}
                            onClick={() => setOpen(isOpen ? null : r.k)}
                          >
                            <Icon name="chevron" />
                          </button>
                          <span className="grow" />
                          {r.owner && /^(human|bot):/.test(r.owner) && <Face actor={r.owner} />}
                          <Menu trigger={<IconButton icon="more" label={`More, ${r.name || 'new stage'}`} size="sm" />}>
                            <MenuItem label="Move up" disabled={locked || i === 0} onSelect={() => swap(i - 1, i)} />
                            <MenuItem label="Move down" disabled={locked || i === rows.length - 1} onSelect={() => swap(i, i + 1)} />
                            <MenuRule />
                            <MenuItem label="Remove stage" disabled={locked} onSelect={() => rowsTo(firstNotSide(rows.filter((_, j) => j !== i)))} />
                          </Menu>
                        </div>
                        {isOpen && (
                          <div className="ps-body">
                            <div className="ps-facts">
                              <div className="w-goal">
                                <Field label="Goal" value={r.purpose ?? ''} onValueChange={(purpose) => put(i, { purpose: purpose.slice(0, 300) })} disabled={locked} />
                              </div>
                              <div className="w-owner">
                                <Select
                                  label="Owner"
                                  options={ownerChoices(r).filter((o) => !r.side || o.value !== 'pick')}
                                  value={r.owner ?? ''}
                                  onValueChange={(owner) => put(i, { owner: owner || null })}
                                  disabled={locked}
                                />
                              </div>
                              {i > 0 && !r.side && (
                                <Field
                                  label="Limit"
                                  type="number"
                                  placeholder="None"
                                  value={r.task_limit ? String(r.task_limit) : ''}
                                  onValueChange={(v) => put(i, { task_limit: Number(v) > 0 ? Math.round(Number(v)) : null })}
                                  disabled={locked}
                                />
                              )}
                              {/* A side stage hangs off the line (dashed node, indented); the first stage is never one. */}
                              {i > 0 && (
                                <span className="ps-side">
                                  <Switch
                                    label="Side"
                                    checked={r.side}
                                    onCheckedChange={(side) => put(i, side ? { side, task_limit: null, owner: r.owner === 'pick' ? null : r.owner } : { side })}
                                    disabled={locked}
                                  />
                                </span>
                              )}
                            </div>
                            {rulesOf && p && (
                              <StageRules
                                pipeline={p.id}
                                stage={rulesOf}
                                stageName={r.name}
                                leave={read?.stages.find((st) => st.id === rulesOf)}
                                edits={{ requirements: r.requirements, on_enter: r.on_enter, skip: shown.skips[rulesOf] }}
                                onEdit={mayEdit ? (e) => editStage(i, rulesOf, e) : undefined}
                                saving={busy}
                                reshaped={reshaped}
                                first={firstMain === r.k}
                                pipelines={pipes.map((x) => ({ id: x.id, name: x.name }))}
                              />
                            )}
                            {/* Notes belong to any saved stage, a side stage's included: a bot there is handed them. */}
                            {r.id && p && <PipelineNotes pipeline={p.id} stage={r.id} mayChange={!!rec.data?.may_change} />}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
                <div className="ps is-add">
                  <i className="ps-node">
                    <Icon name="plus" />
                  </i>
                  <div className="ps-in">
                    <button className="ps-row" type="button" onClick={addStage} disabled={locked}>
                      <span className="ps-name">Add stage</span>
                    </button>
                  </div>
                </div>
              </div>
            )}
          </Section>
        )
      }
    />
  );
}
