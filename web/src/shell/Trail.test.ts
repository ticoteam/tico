import { describe, expect, it } from 'vitest';
import { pageNamed, trailOf, trailWaits, upOf, type TrailNames, type TrailPart } from './Trail';

/* The trail is the address read as the menu names it, then the open page's own name (its h1) when the address does
   not already say it. Written "label → to"; the last part is the open page, with nowhere to go. */
const show = (parts: TrailPart[]) => parts.map((p) => (p.to ? `${p.label} → ${p.to}` : p.label));
const names = (page = '', more: Partial<TrailNames> = {}): TrailNames => ({
  company: 'TIDY',
  pipelines: [{ id: 'legal', name: 'Legal' }],
  page,
  ...more,
});

describe('the trail over every page', () => {
  it.each<[string, string, string[]]>([
    ['/tasks/legal', 'Tasks', ['TIDY → /', 'Tasks → /tasks', 'Legal']],
    ['/tasks/legal/12/details', 'Small-claims redline: customer agreement', ['TIDY → /', 'Tasks → /tasks', 'Legal → /tasks/legal', 'Small-claims redline: customer agreement']],
    ['/tasks/all/12/details', 'A task with no pipeline', ['TIDY → /', 'Tasks → /tasks', 'A task with no pipeline']],
    ['/tasks/legal/edit', 'Legal', ['TIDY → /', 'Tasks → /tasks', 'Legal → /tasks/legal', 'Edit']],
    ['/needs-you', 'Inbox', ['TIDY → /', 'Inbox']],
    ['/threads/mail', 'Mail', ['TIDY → /', 'Inbox → /inbox', 'Mail']],
    ['/inbox', 'Inbox', ['TIDY → /', 'Inbox']],
    ['/threads/th_9', 'Launch plan', ['TIDY → /', 'Inbox → /inbox', 'Launch plan']],
    ['/library/doc_1', 'Returns and refunds', ['TIDY → /', 'Library → /library', 'Files → /library/files', 'Returns and refunds']],
    ['/library/tools', 'Apps', ['TIDY → /', 'Library → /library', 'Apps']],
    ['/library/files', 'report.pdf', ['TIDY → /', 'Library → /library', 'Files → /library/files', 'report.pdf']],
    ['/library/contacts', 'Contacts', ['TIDY → /', 'Company → /company', 'Contacts']],
    ['/settings', 'Settings', ['TIDY → /', 'Settings']],
    ['/settings/people', 'Settings', ['TIDY → /', 'Settings → /settings', 'People']],
    ['/company', 'Company', ['TIDY → /', 'Company']],
    ['/company/finance', 'Finance', ['TIDY → /', 'Company → /company', 'Finance']],
    ['/company/routines', 'Routines', ['TIDY → /', 'Automations', 'Routines']],
    ['/company/listening', 'Listening', ['TIDY → /', 'Automations → /company/routines', 'Listening']],
    ['/company/listening', 'Mentions of us', ['TIDY → /', 'Automations → /company/routines', 'Listening → /company/listening', 'Mentions of us']],
    ['/company/risk/disputes', 'Disputes', ['TIDY → /', 'Company → /company', 'Risk → /company/risk', 'Disputes']],
    ['/alignment', 'Alignment', ['TIDY → /', 'Alignment']],
    ['/alignment', 'Goals & Plans', ['TIDY → /', 'Alignment', 'Goals & Plans']],
    ['/company', 'Overview', ['TIDY → /', 'Company', 'Overview']],
    ['/threads/messaging', 'Messaging', ['TIDY → /', 'Inbox → /inbox', 'Messaging']],
    ['/permissions', 'Access & Budgets', ['TIDY → /', 'Alignment → /alignment', 'Access & Budgets']],
    ['/improve', 'Changes', ['TIDY → /', 'Alignment → /alignment', 'Changes']],
    ['/rules', 'Rules', ['TIDY → /', 'Alignment → /alignment', 'Rules']],
    ['/rules/links', 'Links', ['TIDY → /', 'Alignment → /alignment', 'Rules → /rules', 'Links']],
    ['/updates/daily', 'Updates', ['TIDY → /', 'Updates']],
    ['/updates/archive', 'Archive', ['TIDY → /', 'Updates → /updates', 'Archive']],
    ['/tags/urgent', 'urgent', ['TIDY → /', 'Tags → /tags', 'urgent']],
    ['/calendar', 'Calendar', ['TIDY → /', 'Calendar']],
    ['/next/calendar', 'Calendar', ['TIDY → /', 'Calendar']],
    ['/call/r1', 'Call', ['TIDY → /', 'Calendar → /calendar', 'Call']],
    ['/call/r1', 'Pricing review', ['TIDY → /', 'Calendar → /calendar', 'Pricing review']],
    ['/call/r1', '', ['TIDY → /', 'Calendar → /calendar', 'Call']],
    ['/call/r1', 'Calendar', ['TIDY → /', 'Calendar → /calendar', 'Calendar']],
    ['/call/r1', 'TIDY', ['TIDY → /', 'Calendar → /calendar', 'TIDY']],
  ])('%s, its page named "%s"', (path, page, want) => {
    expect(show(trailOf(path, names(page)))).toEqual(want);
  });

  it('names a teammate from the directory, under Team’s own page', () => {
    expect(show(trailOf('/team/maya', names('Maya Okafor', { who: 'Maya Okafor' })))).toEqual(['TIDY → /', 'Team → /team', 'Maya Okafor']);
    expect(show(trailOf('/team/qa', names('Ubuntu laptop', { who: 'QA Owner' })))).toEqual(['TIDY → /', 'Team → /team', 'QA Owner → /team/qa', 'Ubuntu laptop']);
  });

  it('leaves out what it cannot name yet: the company, a pipeline, a page still loading', () => {
    expect(show(trailOf('/tasks/legal/12/details', { company: '', page: '' }))).toEqual(['Tasks']);
    expect(show(trailOf('/tasks/legal/12/details', names()))).toEqual(['TIDY → /', 'Tasks → /tasks', 'Legal']);
  });
});

describe('a page’s name from its address alone', () => {
  it.each([
    ['/tasks', 'Tasks'],
    ['/company', 'Overview'],
    ['/company/finance', 'Finance'],
    ['/company/routines', 'Routines'],
    ['/company/risk/disputes', 'Disputes'],
    ['/alignment', 'Goals & Plans'],
    ['/permissions', 'Access & Budgets'],
    ['/library/contacts', 'Contacts'],
    ['/next/calendar', 'Calendar'],
  ])('%s is %s', (path, name) => {
    expect(pageNamed(path)).toBe(name);
  });

  it.each(['/', '/tasks/legal', '/tasks/legal/12', '/threads/th_9', '/library/doc_1', '/team/maya', '/call/r1'])('%s has none: only its own read names it', (path) => {
    expect(pageNamed(path)).toBeUndefined();
  });
});

describe("a phone's Back", () => {
  const up = (path: string, page: string) => upOf(trailOf(path, names(page)));
  it('goes one step up the trail', () => {
    expect(up('/tasks/legal/12/details', 'A task')).toEqual({ label: 'Legal', to: '/tasks/legal' });
    expect(up('/settings/people', 'Settings')).toEqual({ label: 'Settings', to: '/settings' });
    expect(up('/library/files', 'report.pdf')).toEqual({ label: 'Files', to: '/library/files' });
  });
  it('goes up to Tasks from a pipeline’s board: Tasks is a page now (Needs you on top)', () => {
    expect(up('/tasks/legal', 'Tasks')).toEqual({ label: 'Tasks', to: '/tasks' });
  });

  it('is not there when the step up is the open page itself', () => {
    expect(up('/company', 'Overview')).toBeUndefined();
    expect(up('/company/routines', 'Routines')).toBeUndefined();
  });

  it('is not there when the step up only passes on (the company, Library) or has no page (Team)', () => {
    expect(up('/calendar', 'Calendar')).toBeUndefined();
    expect(up('/library/files', 'Files')).toBeUndefined();
    expect(upOf(trailOf('/team/maya', names('Maya Okafor', { who: 'Maya Okafor' })))).toBeUndefined();
  });
});

describe('trailWaits', () => {
  const n = { company: 'Fernhill', page: '' };
  it('waits for the names an address cannot say', () => {
    expect(trailWaits('/tasks', { ...n, company: '' })).toBe(true);
    expect(trailWaits('/tasks', n)).toBe(false);
    expect(trailWaits('/team', n)).toBe(false);
    expect(trailWaits('/tasks/eng', { ...n, page: 'Engineering' })).toBe(true);
    expect(trailWaits('/tasks/eng', { ...n, page: 'Engineering', pipelines: [] })).toBe(false);
    expect(trailWaits('/team/qa', { ...n, page: 'QA' })).toBe(true);
    expect(trailWaits('/team/qa', { ...n, page: 'QA', who: 'QA' })).toBe(false);
    expect(trailWaits('/threads/t1', n)).toBe(true);
    expect(trailWaits('/threads/t1', { ...n, page: 'Launch' })).toBe(false);
  });
});
