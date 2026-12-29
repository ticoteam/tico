import { describe, expect, it } from 'vitest';
import { fixHref } from './fixes';
import { installCommands, runnerName } from './install';

describe('health fixes', () => {
  it("take the new app's address, keep outside pages, and drop a page with no new address", () => {
    expect(fixHref({ label: 'Open Computers', href: '#/settings', tab: 'devices' })).toBe('/settings/computers');
    expect(fixHref({ label: 'Open Computer', href: '#/bot/support/computer' })).toBe('/team/support?tab=computer');
    expect(fixHref({ label: 'Open Usage', href: '#/usage' })).toBe('/company/usage');
    expect(fixHref({ label: 'Open task', href: '#/tasks/412' })).toBe('/task/412');
    expect(fixHref({ label: 'Open UUID task', href: '#/tasks/550e8400-e29b-41d4-a716-446655440000' })).toBe('/task/550e8400-e29b-41d4-a716-446655440000');
    expect(fixHref({ label: 'Open GitHub', href: '#/tools/github' })).toBe('/library/tools');
    expect(fixHref({ label: 'Open Webhooks', href: '#/tools/webhooks' })).toBe('/library/tools?kind=webhook');
    expect(fixHref({ label: 'Open Bot Settings', href: '#/bot/support/settings' })).toBe('/team/support?tab=settings');
    expect(fixHref({ label: 'Docs', href: 'https://example.test/docs' })).toBe('https://example.test/docs');
    expect(fixHref({ label: 'Open Runs', href: '#/settings', tab: 'runs' })).toBe('/settings/history');
    expect(fixHref({ label: 'Open Billing', href: '#/settings', tab: 'billing' })).toBe('/settings/billing');
    expect(fixHref({ label: 'Open Social', href: '#/settings/social' })).toBe('/settings/social');
    expect(fixHref({ label: 'Open Cloud', href: '#/settings', tab: 'cloud' })).toBe('/library/tools');
    expect(fixHref({ label: 'Open History', href: '#/settings/history?who=bot:qa' })).toBe('/settings/history?who=agents');
    expect(fixHref({ label: 'Open Meetings', href: '#/meetings' })).toBe('/calendar?view=list');
    expect(fixHref({ label: 'Open Setup', href: '#/welcome' })).toBe('/');
    expect(fixHref({ label: 'Open SQL', href: '#/sql' })).toBeNull();
    expect(fixHref({ label: 'Sign in' })).toBeNull();
  });
});

describe('add computer', () => {
  const config = { runner_url: 'https://tico.example.test', compose_project: 'Tico', runner_compat: { version: '0.6.20' } };

  it('writes the installer line with the code, the name and the release', () => {
    const [main, docker] = installCommands(config, 'https://ignored.test', 'server', 'AB-12cd34', 'Build box');
    expect(runnerName(config, 'AB-12cd34')).toBe('tico-ab12cd34');
    expect(main?.line).toBe(
      "curl -fsSL https://github.com/ticoteam/tico/releases/download/v0.6.20/install.sh -o install.sh && sh install.sh --runner --name tico-ab12cd34 --url https://tico.example.test --code 'AB-12cd34' --label \"Build box\"",
    );
    expect(docker?.line).toContain('ghcr.io/ticoteam/tico-runner:v0.6.20 join --url https://tico.example.test');
  });

  it('gives Windows its PowerShell line, and a quick start joins the server network', () => {
    const [win] = installCommands({}, 'https://here.test', 'windows', 'code1', "Ana's PC");
    expect(win?.line).toContain("-Url https://here.test -Code 'code1' -Label 'Ana''s PC'");
    const [local] = installCommands({ local: true }, 'http://127.0.0.1:8777', 'server', 'code1', 'This computer');
    expect(local?.line).toContain('--url http://server:8765 --server-network tico_default');
  });
});
