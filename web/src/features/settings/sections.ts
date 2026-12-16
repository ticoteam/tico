/* Account holds what the account menu opens on: you, this device's look, your tokens. */
export const SECTION_IDS = [
  'general',
  'people',
  'agents',
  'computers',
  'providers',
  'issue-sync',
  'modules',
  'social',
  'account',
  'security',
  'billing',
  'status',
  'changelog',
] as const;

export type SectionId = (typeof SECTION_IDS)[number];

export const STATUS_VIEWS = ['health', 'monitor', 'history'] as const;
export type StatusView = (typeof STATUS_VIEWS)[number];
export const isStatusView = (v: unknown): v is StatusView => STATUS_VIEWS.includes(v as StatusView);

/** null is the thin line between groups. */
export const NAV: readonly (readonly [SectionId, string] | null)[] = [
  ['general', 'General'],
  ['people', 'People'],
  ['agents', 'Agents'],
  ['computers', 'Computers'],
  ['providers', 'Providers'],
  ['issue-sync', 'Issue sync'],
  ['modules', 'Modules'],
  ['social', 'Social'],
  null,
  ['account', 'Account'],
  ['security', 'Security'],
  ['billing', 'Billing'],
  null,
  ['status', 'Status'],
  ['changelog', 'Changelog'],
];

export const isSection = (v: unknown): v is SectionId => SECTION_IDS.includes(v as SectionId);

export const sectionName = (id: SectionId): string => NAV.find((n) => n?.[0] === id)?.[1] ?? id;
