import { describe, expect, it } from 'vitest';
import { parseDeepLink } from './deeplink';

const companies = [{ id: 'cacme', origin: 'https://acme.example' }];

describe('tico://open links', () => {
  it('reads the open host in any case, as the system hands it over', () => {
    const u = encodeURIComponent('https://acme.example/next/tasks');
    const want = { kind: 'open', companyId: 'cacme', url: 'https://acme.example/next/tasks' };
    expect(parseDeepLink(`tico://open?u=${u}`, companies, 'cacme')).toEqual(want);
    expect(parseDeepLink(`tico://OPEN?u=${u}`, companies, 'cacme')).toEqual(want);
    expect(parseDeepLink(`tico://Open?u=${u}`, companies, 'cacme')).toEqual(want);
  });
});

describe('tico://<path> links', () => {
  it('preserves hash fragments alongside path and query', () => {
    expect(parseDeepLink('tico://next/docs/123?tab=comments#section-2', companies, 'cacme')).toEqual({
      kind: 'open',
      companyId: 'cacme',
      url: 'https://acme.example/next/docs/123?tab=comments#section-2',
    });
    expect(parseDeepLink('tico://next/tasks#item-9', companies, 'cacme')).toEqual({
      kind: 'open',
      companyId: 'cacme',
      url: 'https://acme.example/next/tasks#item-9',
    });
  });
});
