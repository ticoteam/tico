import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { refusal, useAction } from "@/actions";
import { useIdentities } from "@/data/directory";
import {
  stageParts,
  StageRuleEditor,
  useConfirmRemove,
  type StageEvent,
  type StageRule,
  type StageRuleConfirm,
} from "@/features/routines/exports";
import {
  leaveWords,
  lockedReq,
  rulesOnStage,
  stageRuleGroup,
  stageRulesQuery,
} from "@/features/routines/routing";
import { IconButton } from "@/kit/IconButton";
import { toast } from "@/kit/Toast";
import { ReadFault, SidePanel } from "@/pagekinds";
import { mayChangeLine } from "./many";
import { BlockHead, StageLine } from "./MonitorList";
import { pipelineSettingsQuery, type Pipeline } from "./queries";

/** How far a rule reaches beyond this stage, in words: '' when it is this stage's alone. */
export function reachWords(
  r: Pick<StageRule, "pipeline_id" | "stages">,
  pipelineName: string,
): string {
  if (!r.pipeline_id) return "company";
  if (!r.stages.length) return `every stage of ${pipelineName}`;
  return r.stages.length > 1 ? `${r.stages.length} stages` : "";
}

/** What a save changes beyond this stage, asked before it is sent: '' when the rule is this stage's alone. A company
    rule reaches every board, so this board's stages do not measure it; a rule on the whole board acts on its side
    stages too. */
export function wideWords(
  r: Pick<StageRule, "pipeline_id" | "stages">,
  p: Pipeline,
): string {
  if (!r.pipeline_id)
    return "This changes the rule on every stage of every board.";
  const n = r.stages.length || p.stages.length;
  return n > 1 ? `This changes the rule on ${n} stages.` : "";
}

/** What saving an edit asks first: how far the rule reached, or, for a rule on this stage alone, that the edit moves
    it off this stage. '' when it stays this stage's alone. */
export function editWords(
  r: StageRule,
  p: Pipeline,
  stageId: string,
  stageName: string,
): StageRuleConfirm {
  const wide = wideWords(r, p);
  if (wide) return wide;
  return (d) =>
    d.pipeline_id !== r.pipeline_id ||
    (d.stages.length > 0 && !d.stages.includes(stageId))
      ? `This moves the rule off ${stageName}.`
      : "";
}

/** A requirement in words; a decision model check says what it checks. */
function leaveLine(q: Record<string, unknown>): string {
  const rubric =
    q.kind === "check" && !q.line
      ? String(
          (q.settings as Record<string, unknown> | undefined)?.rubric ?? "",
        ).trim()
      : "";
  return rubric ? `${leaveWords(q)}: ${rubric}` : leaveWords(q);
}

/** Whether Edit stage's own lists already carry a rule: its timers on this stage (When stuck, edited there) and its
    Skip this stage when. */
const inStageEditor = (r: StageRule) =>
  r.then === "skip" ||
  (r.stages.length > 0 && r.event.split(",").includes("timer"));

/**
 * The rules of one group (On entering or While here) acting on a stage, one line each: drawn by the stage's Rules and
 * by Edit stage, so a rule shows in both or neither. `onEdit` and `onRemove` are given only for a rule the reader may
 * change; `only` keeps the rules a caller lists itself out.
 */
export function StageRuleLines({
  p,
  rules,
  group,
  only = () => true,
  onEdit,
  onRemove,
}: {
  p: Pipeline;
  rules: readonly StageRule[];
  group: "entering" | "here";
  only?: (r: StageRule) => boolean;
  onEdit?: (r: StageRule) => void;
  onRemove?: (r: StageRule) => void;
}) {
  return rules
    .filter((r) => stageRuleGroup(r) === group && only(r))
    .map((r) => {
      const company = !r.pipeline_id;
      const can =
        p.mayChange && r.can_edit !== false && !r.id.startsWith("tmp:");
      return (
        <StageLine
          key={r.id}
          what={r.name || "this rule"}
          target={`rule:${r.id}`}
          title={company && !can ? "Company rule: Admins change it" : undefined}
          locked={company && !can}
          onEdit={can && onEdit ? () => onEdit(r) : undefined}
          onRemove={can && onRemove ? () => onRemove(r) : undefined}
        >
          <RuleWords r={r} pipelineName={p.name} />
        </StageLine>
      );
    });
}

/** Edit stage's part of a group: the stage's rules in it that Edit stage's own lists do not carry, opened in Rules. */
export function MoreStageRules({
  p,
  stageId,
  group,
  onOpenRules,
}: {
  p: Pipeline;
  stageId: string;
  group: "entering" | "here";
  onOpenRules?: () => void;
}) {
  const all = useQuery(stageRulesQuery("active"));
  const rules = rulesOnStage(all.data?.items ?? [], p.id, stageId);
  if (!rules.some((r) => stageRuleGroup(r) === group && !inStageEditor(r)))
    return null;
  return (
    <div className="sp-box" data-target={`more-rules:${group}`}>
      <StageRuleLines
        p={p}
        rules={rules}
        group={group}
        only={(r) => !inStageEditor(r)}
        onEdit={onOpenRules && (() => onOpenRules())}
      />
    </div>
  );
}

/** One rule as a line: its name, When → If → Then in words, its cost, and how far it reaches. */
function RuleWords({
  r,
  pipelineName,
}: {
  r: StageRule;
  pipelineName: string;
}) {
  const reach = reachWords(r, pipelineName);
  return (
    <>
      {r.name && <span className="sp-ln-w">{r.name}</span>}{" "}
      {stageParts(r).join(" → ")}
      <small>
        {" · "}
        {r.jev ? "1 call" : "free"}
        {reach && ` · ${reach}`}
      </small>
    </>
  );
}

const GROUPS: { key: "entering" | "here"; title: string; event: StageEvent }[] =
  [
    { key: "entering", title: "On entering", event: "enters" },
    { key: "here", title: "While here", event: "timer" },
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
  const all = useQuery(stageRulesQuery("active"));
  const rec = useQuery(pipelineSettingsQuery(p.id));
  const actors = useIdentities()?.actors ?? [];
  const manager = p.manager
    ? (actors.find((a) => a.id === p.manager)?.name ?? p.manager)
    : "";
  const remove = useConfirmRemove();
  const removeRule = useAction("rules.remove");
  const qc = useQueryClient();
  // Edit stage reads its timers from the scoped monitors listing, which these writes do not refresh by themselves.
  const reread = () => void qc.invalidateQueries({ queryKey: ["monitors"] });
  const [open, setOpen] = useState<
    { edit: StageRule } | { add: StageEvent } | null
  >(null);
  const name = stage?.name ?? "";
  const rules = rulesOnStage(all.data?.items ?? [], p.id, stageId);
  const leave = (rec.data?.stages?.find((s) => s.id === stageId)
    ?.requirements ?? []) as Record<string, unknown>[];

  if (open) {
    const rule = "edit" in open ? open.edit : undefined;
    const wide = rule ? wideWords(rule, p) : "";
    return (
      <StageRuleEditor
        rule={rule}
        preset={
          rule
            ? undefined
            : {
                pipeline: p.id,
                stage: stageId,
                event: "add" in open ? open.add : "enters",
              }
        }
        stay
        confirm={rule ? editWords(rule, p, stageId, name) : undefined}
        top={wide && <p className="sp-tnote">{wide}</p>}
        onDone={() => {
          reread();
          setOpen(null);
        }}
        onClose={onClose}
      />
    );
  }

  const edit = (r: StageRule) =>
    r.then === "skip" ? onEditStage?.() : setOpen({ edit: r });
  const drop = (r: StageRule) =>
    remove.confirm(r.name || "this rule", () => {
      void removeRule
        .run({ rule: r.id, kind: "stage", stay: true })
        .then((done) => {
          if (!done.ok) toast(refusal(done, "Couldn't remove the rule"));
          reread();
        });
    });

  return (
    <SidePanel
      className="sp-pnl"
      title={`Rules · ${name}`}
      target={`stage-rules:${stageId}`}
      onClose={onClose}
    >
      {!p.mayChange && <p className="sp-tnote">{mayChangeLine(manager)}</p>}
      {GROUPS.map((g) => {
        const here = rules.filter((r) => stageRuleGroup(r) === g.key);
        return (
          <section key={g.key} className="sp-blk" aria-label={g.title}>
            <BlockHead title={`${g.title} ${here.length}`}>
              {p.mayChange && (
                <IconButton
                  icon="plus"
                  label={`Add rule, ${g.title}`}
                  size="sm"
                  quiet
                  className="sp-tb"
                  onClick={() => setOpen({ add: g.event })}
                />
              )}
            </BlockHead>
            <div className="sp-box">
              {here.length ? (
                <StageRuleLines
                  p={p}
                  rules={here}
                  group={g.key}
                  onEdit={edit}
                  onRemove={drop}
                />
              ) : all.isError ? (
                <ReadFault what="Rules" reads={[all]} inline />
              ) : (
                <p className="sp-tnote">
                  {all.isPending ? "Loading…" : "None yet"}
                </p>
              )}
            </div>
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
              <StageLine
                key={typeof q.id === "string" ? q.id : i}
                what={leaveWords(q)}
                locked={lockedReq(q)}
              >
                {leaveLine(q)}
              </StageLine>
            ))
          ) : rec.isError ? (
            <ReadFault what="Stage" reads={[rec]} inline />
          ) : (
            <p className="sp-tnote">{rec.isPending ? "Loading…" : "Nothing"}</p>
          )}
        </div>
      </section>
      {remove.node}
    </SidePanel>
  );
}
