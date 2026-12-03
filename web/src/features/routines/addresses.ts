// What the routines, rules and runs addresses may say: the address checks read them before the routines' actions load.

/** The Rules tabs, in the mock's order: `?tab=` ('' is Company). */
export const RULE_TABS = ['', 'stages', 'built-in', 'outside', 'due', 'wakes', 'on-tasks', 'suggested'] as const;
export type RuleTab = (typeof RULE_TABS)[number];

/** The range the Runs tab shows when the address names none: the last hour, as the old app opened it. */
export const RUNS_RANGE = '1h';

export const ROUTINE_STATES = ['on', 'failed', 'hold', 'off'] as const;
export type RoutineState = (typeof ROUTINE_STATES)[number];
