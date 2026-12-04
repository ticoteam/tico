import { useQuery, useQueryClient, useSuspenseQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useState } from 'react';
import { reasonIn, useAction } from '@/actions';
import { useActors } from '@/data';
import { skipRuleOn, StageRules, stageRulesQuery, type StageEdits } from '@/features/routines/exports';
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
  /** Skip this stage when, by stage id: the question as edited ('' retires the saved rule). Saved with the pipeline. */
  skips: Record<string, string>;
}

const HAS_TASKS = 'stage_has_tasks';
const CHANGED = 'task_changed';
const NEW: Draft = { facts: { name: '', goal: '', manager: '', owner: '', factory: '', prefix: '', maxSnoozes: '', maxSnoozeHours: '' }, rows: [], skips: {} };
const MOST_SNOOZES = 100;
const LONGEST_SNOOZE_HOURS = 24 * 366;

/** A whole number above zero from a field, or null for none. */
const count = (v: string): number | null => (Number(v) > 0 ? Math.round(Number(v)) : null);
/** Whether a limit's field holds nothing or a whole number from 1 to `most` (backend/pipeline_settings.py). */
const fits = (v: string, most: number) => !v.trim() || (Number.isInteger(Number(v)) && Number(v) >= 1 && Number(v) <= most);
/** A decision model check goes out with its question trimmed: one of only spaces is refused. */
const trimmed = (q: Record<string, unknown>) =>
  q.kind === 'check' ? { ...q, settings: { ...((q.settings ?? {}) as Record<string, unknown>), rubric: String((q.settings as Record<string, unknown> | undefined)?.rubric ?? '').trim() } } : q;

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
  const actors = useActors();
  const save = useAction('tasks.savePipeline');
  const create = useAction('tasks.createPipeline');
  const addRule = useAction('rules.add');
  const editRule = useAction('rules.update');
  const dropRule = useAction('rules.remove');
  const qc = useQueryClient();
  const skipRules = useQuery({ ...stageRulesQuery('active'), enabled: !!p }).data?.items ?? [];
  const [draft, setDraft] = useState<Draft | null>(null);
  /** The record the edits started from: its settings_version is what the save says it read. */
  const [base, setBase] = useState<PipelineSettingsRecord | null>(null);
  /** Why the last save was refused; `move` when moving the removed stages' tasks would let it through. */
  const [held, setHeld] = useState<{ text: string; move: boolean } | null>(null);
  /** Someone saved first: their record, and what they changed. */
  const [clash, setClash] = useState<{ theirs: PipelineSettingsRecord; changed: string[] } | null>(null);
  /** The stage that is open, by its row key. */
  const [open, setOpen] = useState<string | null>(null);
  const shown: Draft | null = draft ?? (p ? (rec.data ? draftOf(rec.data) : null) : NEW);
  const busy = save.pending || create.pending || addRule.pending || editRule.pending || dropRule.pending;
  // One who may not change the pipeline reads its stages' rules but changes nothing.
  const mayEdit = !p || !!rec.data?.may_change;

  const change = (next: Draft) => {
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
    change({ ...shown, rows: next, skips: e.skip !== undefined ? { ...shown.skips, [sid]: e.skip } : shown.skips });
  };
  const named = !!shown && (p ? true : !!shown.facts.name.trim());
  const limitsFit = !shown || (fits(shown.facts.maxSnoozes, MOST_SNOOZES) && fits(shown.facts.maxSnoozeHours, LONGEST_SNOOZE_HOURS));
  const ready = !!draft && named && rows.length > 0 && rows.every((r) => r.name.trim()) && !clash && limitsFit && mayEdit;
  // A new task starts in the first main stage: it can never be skipped.
  const firstMain = rows.find((r) => !r.side)?.k;

  // A removed stage's tasks go to the first saved stage that stays.
  const keep = rows.find((r) => r.id && !r.side);
  const keepId = keep?.id;

  // Who owns the pipeline is the company's owner's and Admins' to choose; a new pipeline is made by one of them.
  const mayChoose = !p || rec.data?.may_choose_owner === true;
  const send = async (moveTo?: { pipeline: string; stage: string }, version?: number, stored?: PipelineSettingsRecord) => {
    if (!shown) return;
    const { facts } = shown;
    const stages = shown.rows.map(({ id, name, side, purpose, owner, task_limit, requirements, on_enter }, i) => ({
      ...(id ? { id } : {}),
      name: name.trim(),
      side,
      purpose: (purpose ?? '').trim(),
      owner: owner ?? null,
      task_limit: side || i === 0 ? null : (task_limit ?? null),
      // Sent only once edited, so a stage left alone keeps what the record has (someone else's save included).
      ...(requirements ? { requirements: requirements.map(trimmed) } : {}),
      ...(on_enter ? { on_enter } : {}),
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

    // Skip this stage when is a stage rule of its own, saved around the pipeline's record: one retired before it (so a
    // gate it conflicts with can be added), one written after it (so a gate it conflicts with can be removed). A stage
    // that can no longer take one shows why in place of the question, and its question is not sent.
    const skipChanges = Object.entries(shown.skips).flatMap(([sid, text]) => {
      const row = shown.rows.find((r) => r.id === sid && !r.side);
      const saved = skipRuleOn(skipRules, p.id, sid);
      if (!row || text.trim() === (saved?.jev ?? '').trim()) return [];
      return [{ sid, name: row.name.trim(), saved, text: text.trim() }];
    });
    for (const c of skipChanges) {
      if (c.text || !c.saved) continue;
      const out = await dropRule.run({ rule: c.saved.id, kind: 'stage', stay: true });
      if (!out.ok) return setHeld({ text: `Couldn't remove Skip this stage when on ${c.name}: ${reasonIn(out) ?? 'try again'}`, move: false });
    }

    const was = base ?? rec.data;
    const now = was ? draftOf(was) : null;
    const pipelineChangedHere = !now || !!moveTo || version != null || JSON.stringify([shown.facts, shown.rows]) !== JSON.stringify([now.facts, now.rows]);
    if (pipelineChangedHere) {
      const seen = version ?? base?.settings_version ?? rec.data?.settings_version;
      const out = await save.run({ pipeline: p.id, ...fields, stages, ...(seen != null ? { version: seen } : {}), ...(moveTo ? { move_to: moveTo } : {}) });
      if (!out.ok) {
        if (out.error === CHANGED && base) {
          try {
            const theirs = await pipelineSettingsNow(p.id);
            setClash({ theirs, changed: pipelineChanged(base, theirs) });
          } catch {
            setHeld({ text: "Couldn't read the pipeline again", move: false });
          }
        } else if (out.error === HAS_TASKS && keep) setHeld({ text: `A removed stage holds tasks. Move them to ${keep.name}?`, move: true });
        else setHeld({ text: out.why ?? (out.error === 'not_allowed' ? who : "Couldn't save the pipeline"), move: false });
        return;
      }
    }

    const refused: string[] = [];
    const kept: Record<string, string> = {};
    for (const c of skipChanges) {
      if (!c.text) continue;
      const stage = { pipeline: p.id, stages: [c.sid], event: 'enters', decisionModel: c.text, then: 'skip' as const };
      const out = c.saved
        ? await editRule.run({ rule: c.saved.id, kind: 'stage', stage })
        : await addRule.run({ kind: 'stage', stay: true, stage: { ...stage, name: `Skip ${c.name}` } });
      if (!out.ok) {
        refused.push(`${c.name}: ${reasonIn(out) ?? "couldn't save it"}`);
        kept[c.sid] = c.text;
      }
    }
    if (refused.length) {
      // What did save stays saved; the refused questions stay on screen to fix and save again.
      const fresh = qc.getQueryData<PipelineSettingsRecord>(pipelineSettingsQuery(p.id).queryKey) ?? rec.data;
      if (fresh) {
        setBase(fresh);
        setDraft({ ...draftOf(fresh), skips: kept });
      }
      const lead = pipelineChangedHere ? 'Saved the pipeline, but Skip this stage when was refused on ' : 'Skip this stage when was refused on ';
      setHeld({ text: `${lead}${refused.join('; ')}`, move: false });
      return;
    }
    setDraft(null);
    setBase(null);
    onClose();
  };

  /** Their record in place of these edits. */
  const loadTheirs = () => {
    setClash(null);
    setDraft(null);
    setBase(null);
  };
  /** These edits over theirs, at their version. */
  const saveMine = () => {
    if (!clash) return;
    const { theirs } = clash;
    setBase(theirs);
    setClash(null);
    void send(undefined, theirs.settings_version, theirs);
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
            <Button onClick={() => send({ pipeline: p.id, stage: keepId })} disabled={busy}>
              Move tasks
            </Button>
          )}
          {clash ? (
            <>
              <Button onClick={loadTheirs}>Load theirs</Button>
              <Button variant="primary" onClick={saveMine} disabled={busy}>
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
                  <Field label="Name" value={facts.name} onValueChange={(name) => fact({ name: name.slice(0, 80) })} autoFocus />
                </div>
              )}
              <div className="w-pgoal">
                <Field label="Goal" value={facts.goal} onValueChange={(goal) => fact({ goal: goal.slice(0, 300) })} />
              </div>
              <div className="w-manager">
                <Select label="Manager" options={choice(agents, 'Not set', facts.manager)} value={facts.manager} onValueChange={(manager) => fact({ manager })} />
              </div>
              <div className="w-owner">
                <Select
                  label="Owner"
                  options={choice([...people, ...agents], 'Not set', facts.owner)}
                  value={facts.owner}
                  onValueChange={(owner) => fact({ owner })}
                  disabled={!mayChoose}
                />
              </div>
              {factories && (
                <Select label="Factory" options={choice(factories, 'None', facts.factory)} value={facts.factory} onValueChange={(factory) => fact({ factory })} />
              )}
              <Field
                label="Prefix"
                value={facts.prefix}
                placeholder={(facts.name || p?.name || '').trim().charAt(0).toUpperCase()}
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
                  disabled={!mayEdit}
                  onValueChange={(v) => fact({ maxSnoozes: v.replace(/[^0-9]/g, '').slice(0, 3) })}
                />
                <Field
                  label="Max snooze hours"
                  type="number"
                  placeholder="No limit"
                  value={facts.maxSnoozeHours}
                  error={fits(facts.maxSnoozeHours, LONGEST_SNOOZE_HOURS) ? undefined : `From 1 to ${LONGEST_SNOOZE_HOURS}`}
                  disabled={!mayEdit}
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
                <Button icon="plus" onClick={addStage}>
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
                          <Field label="Name" labelHidden value={r.name} onValueChange={(name) => put(i, { name })} />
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
                            <MenuItem label="Move up" disabled={i === 0} onSelect={() => swap(i - 1, i)} />
                            <MenuItem label="Move down" disabled={i === rows.length - 1} onSelect={() => swap(i, i + 1)} />
                            <MenuRule />
                            <MenuItem label="Remove stage" onSelect={() => rowsTo(firstNotSide(rows.filter((_, j) => j !== i)))} />
                          </Menu>
                        </div>
                        {isOpen && (
                          <div className="ps-body">
                            <div className="ps-facts">
                              <div className="w-goal">
                                <Field label="Goal" value={r.purpose ?? ''} onValueChange={(purpose) => put(i, { purpose: purpose.slice(0, 300) })} />
                              </div>
                              <div className="w-owner">
                                <Select
                                  label="Owner"
                                  options={ownerChoices(r).filter((o) => !r.side || o.value !== 'pick')}
                                  value={r.owner ?? ''}
                                  onValueChange={(owner) => put(i, { owner: owner || null })}
                                />
                              </div>
                              {i > 0 && !r.side && (
                                <Field
                                  label="Limit"
                                  type="number"
                                  placeholder="None"
                                  value={r.task_limit ? String(r.task_limit) : ''}
                                  onValueChange={(v) => put(i, { task_limit: Number(v) > 0 ? Math.round(Number(v)) : null })}
                                />
                              )}
                              {/* A side stage hangs off the line (dashed node, indented); the first stage is never one. */}
                              {i > 0 && (
                                <span className="ps-side">
                                  <Switch
                                    label="Side"
                                    checked={r.side}
                                    onCheckedChange={(side) => put(i, side ? { side, task_limit: null, owner: r.owner === 'pick' ? null : r.owner } : { side })}
                                  />
                                </span>
                              )}
                            </div>
                            {rulesOf && p && (
                              <StageRules
                                pipeline={p.id}
                                stage={rulesOf}
                                stageName={r.name}
                                leave={rec.data?.stages.find((st) => st.id === rulesOf)}
                                edits={{ requirements: r.requirements, on_enter: r.on_enter, skip: shown.skips[rulesOf] }}
                                onEdit={mayEdit ? (e) => editStage(i, rulesOf, e) : undefined}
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
                    <button className="ps-row" type="button" onClick={addStage}>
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
