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
