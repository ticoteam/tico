// A teammate's page tabs and Add teammate's steps: the address checks read them before the team's actions load.

export const TABS = ['settings', 'instructions', 'model', 'computer', 'screen', 'slack'] as const;
export type Tab = (typeof TABS)[number];

export const ADD_STEPS = ['pick', 'new', 'template', 'person', 'cloud'] as const;
export type AddStep = (typeof ADD_STEPS)[number];
