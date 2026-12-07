import { describe, expect, it } from 'vitest';
import { barFolded, fromPage, pageAt } from './pageOwner';

/* Every route reaches the page map (master plan P5): one address per route file, and who answers there. A new route
   file fails here until it is mapped. backend/tests/test_page_owners.py checks each company page's key is a PAGES key. */
const ROUTES: Record<string, [path: string, page: string, owner: 'page' | 'tico' | null]> = {
  '[_]dev.dot.tsx': ['/_dev/dot', '_dev', null],
  '[_]dev.kinds.tsx': ['/_dev/kinds', '_dev', null],
  'alignment.tsx': ['/alignment', 'goals', 'page'],
  'limits.tsx': ['/limits', 'limits', 'page'],
  'calendar.tsx': ['/calendar', 'calendar', 'tico'],
  'call.$room.tsx': ['/call/r1', 'call', null],
  'company.finance.tsx': ['/company/finance', 'finance', 'page'],
  // the old Growth address: it only passes on to Strategy
  'company.growth.tsx': ['/company/growth', 'company', 'page'],
  'company.index.tsx': ['/company', 'company', 'page'],
  // the old Listening address: it only passes on to Market
  'company.listening.tsx': ['/company/listening', 'company', 'page'],
  'company.market.tsx': ['/company/market', 'strategy', 'page'],
  'company.products.tsx': ['/company/products', 'products', 'page'],
  'company.risk.tsx': ['/company/risk', 'risk', 'page'],
  'company.risk_.disputes.tsx': ['/company/risk/disputes', 'risk', 'page'],
  'company.routines.tsx': ['/company/routines', 'automations', 'page'],
  'company.rules.tsx': ['/company/rules', 'rules', 'page'],
  'company.rules_.links.tsx': ['/company/rules/links', 'rules', 'page'],
  'company.strategy.tsx': ['/company/strategy', 'strategy', 'page'],
  'company.strategy_.$tab.tsx': ['/company/strategy/brand', 'strategy', 'page'],
  'company.usage.tsx': ['/company/usage', 'usage', 'page'],
  // old Flow links: they only pass on, to the task and to the Inbox
  'flow.$task.tsx': ['/flow/t1', 'flow', null],
  'flow.index.tsx': ['/flow', 'flow', null],
  'improve.tsx': ['/improve', 'improve', 'tico'],
  'inbox.tsx': ['/inbox', 'inbox', 'tico'],
  'index.tsx': ['/', 'tasks', 'page'],
  'learned.tsx': ['/learned', 'learned', 'tico'],
  'library.$doc.tsx': ['/library/d1', 'docs', 'page'],
  'library.contacts.tsx': ['/library/contacts', 'contacts', 'page'],
  'library.docs.tsx': ['/library/docs', 'docs', 'page'],
  'library.files.tsx': ['/library/files', 'docs', 'page'],
  'library.pages.tsx': ['/library/pages', 'docs', 'page'],
  'library.index.tsx': ['/library', 'docs', 'page'],
  'library.skills.tsx': ['/library/skills', 'skills', 'page'],
  'library.tools.tsx': ['/library/tools', 'tools', 'page'],
  'needs-you.tsx': ['/needs-you', 'inbox', 'tico'],
  'permissions.tsx': ['/permissions', 'settings', 'page'],
  'roadmap.tsx': ['/roadmap', 'roadmap', 'page'],
  'rules.tsx': ['/rules', 'rules', 'page'],
  'rules_.links.tsx': ['/rules/links', 'rules', 'page'],
  'settings.$section.tsx': ['/settings/agents', 'settings', 'page'],
  'settings.index.tsx': ['/settings', 'settings', 'page'],
  'settings.style-guide.tsx': ['/settings/style-guide', 'style-guide', null],
  'tags.$tag.tsx': ['/tags/vip', 'tags', 'page'],
  'tags.index.tsx': ['/tags', 'tags', 'page'],
  'task.$task.tsx': ['/task/t1', 'task', null],
  'tasks.$pipeline.$task.$tab.tsx': ['/tasks/eng/7/files', 'task', null],
  'tasks.$pipeline.$task.index.tsx': ['/tasks/eng/7', 'task', null],
  'tasks.$pipeline.edit.tsx': ['/tasks/eng/edit', 'tasks', 'page'],
  'tasks.$pipeline.index.tsx': ['/tasks/eng', 'tasks', 'page'],
  'tasks.all.tsx': ['/tasks/all', 'tasks', 'page'],
  'tasks.index.tsx': ['/tasks', 'tasks', 'page'],
  'team.$who.tsx': ['/team/scout', 'teammate', null],
  'team.index.tsx': ['/team', 'teammate', null],
  'threads.$thread.tsx': ['/threads/th1', 'thread', null],
  'threads.catch-up.tsx': ['/threads/catch-up', 'threads', 'tico'],
  'threads.index.tsx': ['/threads', 'threads', 'tico'],
  'threads.mail.tsx': ['/threads/mail', 'mail', 'tico'],
  'threads.messaging.tsx': ['/threads/messaging', 'messaging', 'page'],
  'updates.$tab.tsx': ['/updates/daily', 'goals', 'page'],
  'updates.index.tsx': ['/updates', 'goals', 'page'],
};

describe('the page map', () => {
  it('maps every route file to its page and who answers there', () => {
    const files = Object.keys(import.meta.glob('../routes/*.tsx'))
      .map((f) => f.replace('../routes/', ''))
      .filter((f) => f !== '__root.tsx')
      .sort();
    expect(files).toEqual(Object.keys(ROUTES).sort());
    for (const [file, [path, page, owner]] of Object.entries(ROUTES)) {
      const at = pageAt(path);
      expect([file, at.page, at.owner]).toEqual([file, page, owner]);
      expect(pageAt(`/next${path === '/' ? '' : path}`)).toEqual(at);
    }
  });

  it('names the personal pages Tico’s, and maps every Settings section to Settings', () => {
    for (const path of ['/calendar', '/threads/mail', '/needs-you', '/learned']) expect(pageAt(path).owner).toBe('tico');
    for (const path of ['/settings', '/settings/general', '/settings/account', '/settings/computers', '/settings/changelog', '/settings/history']) {
      expect(pageAt(path)).toEqual({ page: 'settings', label: 'Settings', owner: 'page' });
    }
  });

  it('reads only its own entries for an address part, never one an object inherits @4857-S12', () => {
    expect(pageAt('/company/constructor')).toEqual({ page: 'company', label: 'Company', owner: 'page' });
    expect(pageAt('/settings/__proto__').page).toBe('settings');
    expect(pageAt('/library/toString')).toEqual({ page: 'docs', label: 'Docs', owner: 'page', item: { kind: 'doc', id: 'toString' } });
  });

  it('names the mail open in Mail, as its box and thread, for Ask Tico @4857-S17', () => {
    expect(fromPage(pageAt('/threads/mail', '?box=help%40acme.example&open=th1'))).toEqual({
      page: 'mail',
      label: 'Mail',
      item: { kind: 'mail', id: 'help@acme.example/th1' },
    });
    expect(pageAt('/threads/mail', '?box=help%40acme.example').item).toBeUndefined();
  });

  it('names a watch open over Market Listening’s, so its owner answers there, and Market alone the Strategy Owner’s', () => {
    expect(pageAt('/company/market', '?watch=w1&match=m1')).toEqual({ page: 'listening', label: 'Listening', owner: 'page', item: { kind: 'automation', id: 'w1' } });
    expect(pageAt('/next/company/market', '?watch=w1').page).toBe('listening');
    expect(pageAt('/company/market', '?panel=definition')).toEqual({ page: 'strategy', label: 'Market', owner: 'page' });
    expect(pageAt('/company/strategy', '?watch=w1').page).toBe('strategy');
  });

  it('names a channel or a KPI open beside Strategy’s numbers Growth’s, so the Growth Manager answers there', () => {
    expect(pageAt('/company/strategy', '?month=2026-10&panel=channel%3Asearch')).toEqual({ page: 'growth', label: 'Growth', owner: 'page', item: { kind: 'channel', id: 'search' } });
    expect(pageAt('/next/company/strategy', '?panel=kpi%3Ak1').item).toEqual({ kind: 'kpi', id: 'k1' });
    expect(pageAt('/company/strategy', '?panel=kpi-edit%3Ak1').item).toEqual({ kind: 'kpi', id: 'k1' });
    expect(pageAt('/company/strategy', '?panel=kpi-new%3Ag1')).toEqual({ page: 'growth', label: 'Growth', owner: 'page' });
    // the strategy alone, Brand, and a word that is no Growth panel are the Strategy Owner's
    expect(pageAt('/company/strategy', '?v=2').page).toBe('strategy');
    expect(pageAt('/company/strategy/brand', '?panel=channel%3Asearch').page).toBe('strategy');
    expect(pageAt('/company/strategy', '?panel=channelx').page).toBe('strategy');
    // the panels Strategy's address keeps, and no others: Add KPI on no goal is Growth's, a spaced id is dropped there
    expect(pageAt('/company/strategy', '?panel=kpi-new%3A').page).toBe('growth');
    expect(pageAt('/company/strategy', '?panel=channel%3Aa%20b').page).toBe('strategy');
  });

  it('carries the open item as a pointer, with no words, in from_page', () => {
    expect(fromPage(pageAt('/library/d%201'))).toEqual({ page: 'docs', label: 'Docs', item: { kind: 'doc', id: 'd 1' } });
    expect(fromPage(pageAt('/tasks/eng'))).toEqual({ page: 'tasks', label: 'Tasks', item: { kind: 'pipeline', id: 'eng' } });
    expect(fromPage(pageAt('/alignment'))).toEqual({ page: 'goals', label: 'Alignment' });
  });

  it('opens the bar on a wide window, folds it under, keeps a hand choice, and an ask opens it', () => {
    expect([barFolded(undefined, false, true), barFolded(undefined, false, false)]).toEqual([false, true]);
    expect([barFolded(true, false, true), barFolded(false, false, false)]).toEqual([true, false]);
    expect(barFolded(true, true, false)).toBe(false);
  });
});
