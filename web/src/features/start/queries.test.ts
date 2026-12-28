import { describe, expect, it } from 'vitest';
import { ApiError } from '@/api/client';
import { backAddress, signInHref } from './Cards';
import { screenFor } from './queries';

const err = (status: number, signIn: string | null = null) => new ApiError(status, 'x', 'Not on the list', false, signIn);

describe('where a person lands @s1155 @s1156 @s1157 @s1195', () => {
  it('names the card for what the server answered', () => {
    expect(screenFor(null)).toBeNull();
    expect(screenFor(err(401, '/auth/sign-in'))).toBe('signin');
    expect(screenFor(err(401))).toBe('signed-out');
    expect(screenFor(err(403))).toBe('refused');
    expect(screenFor(err(0))).toBe('down');
    expect(screenFor(new TypeError('fetch failed'))).toBe('down');
  });
});

describe('the address sign-in comes back to', () => {
  it('is the path and its page words only: never a fragment, a one-time value or a script', () => {
    expect(backAddress('/library/skills', '?connect=WXYZ-2345&tab=installed')).toBe('/library/skills?tab=installed');
    expect(backAddress('/library/tools', '?tool=github&github=installed&code=c0de-xyz&state=forged')).toBe('/library/tools?tool=github');
    expect(backAddress('/company/routines', '?panel=hook:h1&next=https://evil.example/x')).toBe('/company/routines?panel=hook%3Ah1');
    expect(backAddress('/tasks', '?view=%3Cscript%3E')).toBe('/tasks');
    expect(backAddress('/settings/people', '?open=p2&ticket=tk-1')).toBe('/settings/people?open=p2');
  });

  it.each([
    '/library/files?file=file-44dab75accd1&v=3',
    '/threads/0c6856cd-4ff8-4ea8-a9a0-1fae7077cecc?m=9c501f04-747c-46b3-a52a-9daa89b06c36',
    '/alignment?goal=goal-12',
    '/company/risk?risk=risk-7',
    '/company/listening?watch=w-1&match=m-2',
    '/library/skills?proposal=p-9',
  ])('still opens the one thing the link was for: %s', (link) => {
    const at = new URL(link, 'https://tico.example');
    expect(backAddress(at.pathname, at.search)).toBe(link);
  });

  it('is added to the sign-in path', () => {
    expect(signInHref('/auth/login?x=1', '/tasks')).toBe('/auth/login?x=1&next=%2Ftasks');
  });
});
