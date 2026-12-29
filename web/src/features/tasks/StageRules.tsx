import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { refusal, useAction } from "@/actions";
import {
  stageParts,
  StageRuleEditor,
  useConfirmRemove,
  type StageRule,
  type StageRuleConfirm,
} from "@/features/routines/exports";
import {
  rulesOnStage,
  stageRuleGroup,
  stageRulesQuery,
} from "@/features/routines/routing";
import { toast } from "@/kit/Toast";
import { StageLine } from "./MonitorList";
import type { Pipeline } from "./queries";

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

/** Whether Edit stage's own lists already carry a rule: its timers on this stage (When stuck, edited there) and its
    Skip this stage when. */
const inStageEditor = (r: StageRule) =>
  r.then === "skip" ||
  (r.stages.length > 0 && r.event.split(",").includes("timer"));

/**
 * The rules of one group (On entering or While here) acting on a stage, one line each. `onEdit` and `onRemove` are
 * given only for a rule the reader may change; `only` keeps the rules a caller lists itself out.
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

/** Edit stage's part of a group: the stage's rules in it that Edit stage's own lists do not carry, edited inline. */
export function MoreStageRules({
  p,
  stageId,
  group,
  onEdit,
  onRemove,
}: {
  p: Pipeline;
  stageId: string;
  group: "entering" | "here";
  onEdit?: (r: StageRule) => void;
  onRemove?: (r: StageRule) => void;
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
        onEdit={onEdit}
        onRemove={onRemove}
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

/** Inline edit and remove for stage rules shown inside Edit stage, reusing StageRuleEditor and useConfirmRemove. */
export function useInlineStageRule({
  p,
  stageId,
  stageName,
  onClose,
}: {
  p: Pipeline | undefined;
  stageId: string;
  stageName: string;
  onClose: () => void;
}) {
  const [editing, setEditing] = useState<StageRule | null>(null);
  const remove = useConfirmRemove();
  const removeRule = useAction("rules.remove");
  const qc = useQueryClient();
  // Edit stage reads its timers from the scoped monitors listing, which these writes do not refresh by themselves.
  const reread = () => void qc.invalidateQueries({ queryKey: ["monitors"] });

  const drop = (r: StageRule) =>
    remove.confirm(r.name || "this rule", () => {
      void removeRule
        .run({ rule: r.id, kind: "stage", stay: true })
        .then((done) => {
          if (!done.ok) toast(refusal(done, "Couldn't remove the rule"));
          reread();
        });
    });

  const wide = editing && p ? wideWords(editing, p) : "";
  const editor =
    editing && p ? (
      <StageRuleEditor
        rule={editing}
        stay
        confirm={editWords(editing, p, stageId, stageName)}
        top={wide && <p className="sp-tnote">{wide}</p>}
        onDone={() => {
          reread();
          setEditing(null);
        }}
        onClose={onClose}
      />
    ) : null;

  return { edit: setEditing, drop, editor, confirmNode: remove.node };
}
