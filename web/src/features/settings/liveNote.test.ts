import { describe, expect, it } from 'vitest';
import { liveNote } from './queries';

describe('liveNote', () => {
  const slow = 'Antigravity has not started after 90 seconds. Its runtime may be stuck starting on this machine.';

  it('shows what the computer says while the sign-in still runs', () => {
    expect(liveNote({ kind: 'antigravity_login', state: 'starting', message: slow })).toBe(slow);
    expect(liveNote({ kind: 'antigravity_login', state: 'waiting', message: slow })).toBe(slow);
  });

  it('shows nothing once it ended or when the computer said nothing', () => {
    expect(liveNote({ kind: 'antigravity_login', state: 'failed', message: slow })).toBeNull();
    expect(liveNote({ kind: 'antigravity_login', state: 'starting', message: '' })).toBeNull();
    expect(liveNote({ kind: 'antigravity_login' })).toBeNull();
  });
});
