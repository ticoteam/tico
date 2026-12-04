// What the routines, rules and runs addresses may say: the address checks read them before the routines' actions load.

/** The flat Rules table's scope filter pills (`?scope=`, omitted is All). */
export const RULE_SCOPES = ['all', 'internal', 'external', 'pipelines', 'agents', 'system'] as const;
export type RuleScope = (typeof RULE_SCOPES)[number];

/** The flat Rules table's action filter dropdown (`?action=`, '' is All actions). */
export const RULE_ACTIONS = ['', 'wake', 'block', 'hold', 'move_forward', 'create_task', 'note'] as const;
export type RuleActionFilter = (typeof RULE_ACTIONS)[number];

/** Legacy Rules `?tab=` values accepted only to normalize/redirect cleanly. */
export const RULE_TABS = ['', 'stages', 'built-in', 'outside', 'due', 'wakes', 'on-tasks', 'suggested'] as const;
export type RuleTab = (typeof RULE_TABS)[number];

/** The range the Runs tab shows when the address names none: the last hour, as the old app opened it. */
export const RUNS_RANGE = '1h';

export const ROUTINE_STATES = ['on', 'failed', 'hold', 'off'] as const;
export type RoutineState = (typeof ROUTINE_STATES)[number];
