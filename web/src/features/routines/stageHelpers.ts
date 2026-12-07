import type { StageRule } from './types';

export type StageReq = Record<string, unknown>;

/** A stage's Skip this stage when as edited: its question ('' retires the rule), and the rule it was when the first
    edit was made (none: there was none), so a save over a rule someone changed since is refused, not lost. */
export interface SkipDraft {
  text: string;
  ruleId: string | null;
  revision: number | null;
  /** The question as it was read. */
  was: string;
}

/** The longest Skip this stage when, and the longest Ready to leave when one may write (the server's TEXT_MAX). */
export const RULE_TEXT_MAX = 1000;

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
const settingsOf = (q: StageReq) => (q.settings ?? {}) as Record<string, unknown>;
const conditionOf = (q: StageReq) => (str(q.kind) === 'item' ? str(q.condition) : str(q.kind));
const peopleOnly = (q: StageReq) => (str(q.kind) === 'ok' || str(q.kind) === 'page') && str(q.who_oks) === 'people_only';

/** A requirement in words: "Approve <page>", its own line, or its kind's (or its condition's) name. */
export function leaveWords(q: StageReq): string {
  const kind = str(q.kind);
  if (kind === 'page' && str(settingsOf(q).document)) return `Approve ${str(settingsOf(q).document)}`;
  if (str(q.line)) return str(q.line);
  if (kind === 'ok' && peopleOnly(q)) return 'Human approval';
  if (kind === 'item') return KINDS[str(q.condition)] || str(q.condition) || 'An item';
  return KINDS[kind] || kind;
}

/** Whether nobody moves a task past it: the record says so, or its condition is one that never may. */
export const lockedReq = (q: StageReq) => q.can_push_past === false || HARD.has(conditionOf(q));

/**
 * Why the stage cannot carry a Skip this stage when, as the server's 422 says it (backend/stage_rules.py skip_problem),
 * from the draft: the first work stage, a stage that acts on enter, or one with a gate nobody pushes past or only a
 * person OKs. '' when it can.
 */
export function skipBlocked(
  stage: { name: string; first: boolean; on_enter: Record<string, unknown>; requirements: readonly StageReq[] },
  pipelineName: (id: string) => string = (id) => id,
): string {
  const name = stage.name.trim() || 'This stage';
  if (stage.first) return `${name} is the pipeline's first stage: a new task would skip it as it is filed.`;
  if (Object.keys(stage.on_enter).length) {
    const what =
      str(stage.on_enter.act) === 'github.queue'
        ? 'queues PRs to merge'
        : str(stage.on_enter.file_into)
          ? `files a task into ${pipelineName(str(stage.on_enter.file_into))}`
          : 'does something';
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

/** Whether a live rule acts on a pipeline's stage, as the server's `listed` reads it: the company's (no pipeline), the
    whole pipeline's (no stages) or one naming the stage. A rule on one task acts only there, so it is no stage's. */
export const actsOnStage = (r: StageRule, pipeline: string, stage: string) =>
  r.status === 'active' && !r.target_id && (!r.pipeline_id || (r.pipeline_id === pipeline && (!r.stages.length || r.stages.includes(stage))));

/** The live rules that act on a stage. */
export const rulesOnStage = (rules: readonly StageRule[], pipeline: string, stage: string) => rules.filter((r) => actsOnStage(r, pipeline, stage));

/** When a stage rule acts: as a task enters (or its owner changes, or Skip this stage when), or while it is here (a
    timer, or an agent's snooze). */
export const stageRuleGroup = (r: Pick<StageRule, 'event' | 'then'>): 'entering' | 'here' => {
  if (r.then === 'skip') return 'entering';
  const first = r.event.split(',')[0] ?? '';
  return first === 'enters' || first === 'owner_changes' ? 'entering' : 'here';
};
