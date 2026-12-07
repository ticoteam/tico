import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { useAction } from '@/actions';
import { useIdentities } from '@/data/directory';
import { stageParts, StageRuleEditor, useConfirmRemove, type StageEvent, type StageRule } from '@/features/routines/exports';
import { leaveWords, lockedReq, rulesOnStage, stageRuleGroup, stageRulesQuery } from '@/features/routines/routing';
import { IconButton } from '@/kit/IconButton';
import { SidePanel } from '@/pagekinds';
import { mayChangeLine } from './many';
import { BlockHead, StageLine } from './MonitorList';
import { pipelineSettingsQuery, type Pipeline } from './queries';

/** How far a rule reaches beyond this stage, in words: '' when it is this stage's alone. */
export function reachWords(r: Pick<StageRule, 'pipeline_id' | 'stages'>, pipelineName: string): string {
  if (!r.pipeline_id) return 'company';
  if (!r.stages.length) return `every stage of ${pipelineName}`;
  return r.stages.length > 1 ? `${r.stages.length} stages` : '';
}

/** How many stages a save changes the rule on: every work stage of the pipeline, or the ones it names. */
const stagesReached = (r: Pick<StageRule, 'pipeline_id' | 'stages'>, p: Pipeline) => (r.stages.length ? r.stages.length : p.stages.filter((s) => !s.side).length);

/** One rule as a line: its name, When → If → Then in words, its cost, and how far it reaches. */
function RuleWords({ r, pipelineName }: { r: StageRule; pipelineName: string }) {
  const reach = reachWords(r, pipelineName);
  return (
    <>
      {r.name && <span className="sp-ln-w">{r.name}</span>} {stageParts(r).join(' → ')}
      <small>
        {' · '}
        {r.jev ? '1 call' : 'free'}
        {reach && ` · ${reach}`}
      </small>
    </>
  );
}

const GROUPS: { key: 'entering' | 'here'; title: string; event: StageEvent }[] = [
  { key: 'entering', title: 'On entering', event: 'enters' },
  { key: 'here', title: 'While here', event: 'timer' },
];

/**
 * A stage's rules beside the board (the stage's ⋯ → Rules): every rule that acts on it, grouped by when it acts, and
 * what it takes to leave. Whoever may change the board adds, edits and removes them here; everyone else reads them.
 */
export function StageRulesPanel({
  p,
  stageId,
  onEditStage,
  onClose,
}: {
  p: Pipeline;
  stageId: string;
  /** Opens the stage in Edit stage, for what is changed there (To leave, Skip this stage when). */
  onEditStage?: () => void;
  onClose: () => void;
}) {
  const stage = p.stages.find((s) => s.id === stageId);
  const all = useQuery(stageRulesQuery('active'));
  const rec = useQuery(pipelineSettingsQuery(p.id));
  const actors = useIdentities()?.actors ?? [];
  const manager = p.manager ? (actors.find((a) => a.id === p.manager)?.name ?? p.manager) : '';
  const remove = useConfirmRemove();
  const removeRule = useAction('rules.remove');
  const [open, setOpen] = useState<{ edit: StageRule } | { add: StageEvent } | null>(null);
  const name = stage?.name ?? '';
  const rules = rulesOnStage(all.data?.items ?? [], p.id, stageId);
  const leave = (rec.data?.stages?.find((s) => s.id === stageId)?.requirements ?? []) as Record<string, unknown>[];

  if (open) {
    const rule = 'edit' in open ? open.edit : undefined;
    const n = rule ? stagesReached(rule, p) : 1;
    return (
      <StageRuleEditor
        rule={rule}
        preset={rule ? undefined : { pipeline: p.id, stage: stageId, event: 'add' in open ? open.add : 'enters' }}
        stay
        top={n > 1 && <p className="sp-tnote">This changes the rule on {n} stages.</p>}
        onDone={() => setOpen(null)}
        onClose={onClose}
      />
    );
  }

  const line = (r: StageRule) => {
    const skip = r.then === 'skip';
    const company = !r.pipeline_id;
    const can = p.mayChange && r.can_edit !== false && !r.id.startsWith('tmp:');
    return (
      <StageLine
        key={r.id}
        what={r.name || 'this rule'}
        target={`rule:${r.id}`}
        title={company && !can ? 'Company rule: Admins change it' : undefined}
        locked={company && !can}
        onEdit={can ? () => (skip ? onEditStage?.() : setOpen({ edit: r })) : undefined}
        onRemove={can ? () => remove.confirm(r.name || 'this rule', () => void removeRule.run({ rule: r.id, kind: 'stage', stay: true })) : undefined}
      >
        <RuleWords r={r} pipelineName={p.name} />
      </StageLine>
    );
  };

  return (
    <SidePanel className="sp-pnl" title={`Rules · ${name}`} target={`stage-rules:${stageId}`} onClose={onClose}>
      {!p.mayChange && <p className="sp-tnote">{mayChangeLine(manager)}</p>}
      {GROUPS.map((g) => {
        const here = rules.filter((r) => stageRuleGroup(r) === g.key);
        return (
          <section key={g.key} className="sp-blk" aria-label={g.title}>
            <BlockHead title={`${g.title} ${here.length}`}>
              {p.mayChange && <IconButton icon="plus" label={`Add rule, ${g.title}`} size="sm" quiet className="sp-tb" onClick={() => setOpen({ add: g.event })} />}
            </BlockHead>
            <div className="sp-box">{here.length ? here.map(line) : <p className="sp-tnote">{all.isPending ? 'Loading…' : 'None yet'}</p>}</div>
          </section>
        );
      })}
      <section className="sp-blk" aria-label="To leave">
        <BlockHead title={`To leave ${leave.length}`}>
          {p.mayChange && onEditStage && (
            <button type="button" className="sp-mini" onClick={onEditStage}>
              Edit stage
            </button>
          )}
        </BlockHead>
        <div className="sp-box">
          {leave.length ? (
            leave.map((q, i) => (
              <StageLine key={typeof q.id === 'string' ? q.id : i} what={leaveWords(q)} locked={lockedReq(q)}>
                {leaveWords(q)}
              </StageLine>
            ))
          ) : (
            <p className="sp-tnote">{rec.isPending ? 'Loading…' : 'Nothing'}</p>
          )}
        </div>
      </section>
      {remove.node}
    </SidePanel>
  );
}

/** Whether Edit stage's own lists already carry a rule: its timers on this stage (While here, edited there) and its
    Skip this stage when. */
const inStageEditor = (r: StageRule) => r.then === 'skip' || (r.stages.length > 0 && r.event.split(',').includes('timer'));

/**
 * Edit stage's view of the rest of the stage's rules: those acting on it as a task enters or an agent snoozes, and those
 * on the whole board or the company, so a rule never shows in the stage's Rules and not here. They are changed in Rules.
 */
export function AlsoActingHere({ p, stageId, onOpenRules }: { p: Pipeline; stageId: string; onOpenRules?: () => void }) {
  const all = useQuery(stageRulesQuery('active'));
  const rest = rulesOnStage(all.data?.items ?? [], p.id, stageId).filter((r) => !inStageEditor(r));
  if (!rest.length) return null;
  return (
    <section className="sp-blk" aria-label="Also acting here">
      <BlockHead title={`Also acting here ${rest.length}`}>
        {onOpenRules && (
          <button type="button" className="sp-mini" onClick={onOpenRules}>
            Rules
          </button>
        )}
      </BlockHead>
      <div className="sp-box">
        {rest.map((r) => (
          <StageLine key={r.id} what={r.name || 'this rule'} target={`rule:${r.id}`}>
            <RuleWords r={r} pipelineName={p.name} />
          </StageLine>
        ))}
      </div>
    </section>
  );
}
