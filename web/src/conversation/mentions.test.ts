import { describe, expect, it } from 'vitest';
import type { Actor } from '@/data';
import { mentionMatches, mentionText, namedMentions } from './mentions';

interface Case {
  query: string;
  first?: string[];
  only?: string[];
  want: string[];
}

// The case list the server's picker (backend/mention_search.py, GET /api/v2/mentions) passes too, so the two orders
// never drift. Read with node's fs: web's types leave node out.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
const list = JSON.parse(fs.readFileSync(new URL('../../../backend/tests/fixtures/mention_ranking.json', here), 'utf8')) as {
  me: string;
  actors: Actor[];
  handles: Record<string, string>;
  cases: Case[];
};

describe('the @ list', () => {
  it('writes each pick as the server reads it', () => {
    for (const [id, handle] of Object.entries(list.handles)) expect(mentionText(list.actors.find((a) => a.id === id)!)).toBe(handle);
  });

  it('draws an agent’s @slug by its name, and leaves people, addresses, code and links as written', () => {
    const release: Actor = { id: 'bot:7f3a', kind: 'agent', name: 'Release_Owner', slug: 'release' };
    const byId = { 'bot:7f3a': release, '7f3a': release, release, sam: { id: 'human:sam', kind: 'person', name: 'Sam Park' } as Actor };
    expect(namedMentions('@release, and (@release) with @sam', byId)).toBe('@Release\\_Owner, and (@Release\\_Owner) with @sam');
    const kept = 'a@release.example `@release` [@release](/x) x.example/@release @release-notes @7f3a @constructor';
    expect(namedMentions(kept, byId)).toBe(kept);
    expect(namedMentions('@release', undefined)).toBe('@release');
  });

  it.each(list.cases)('ranks "$query" as the server does', ({ query, first, only, want }) => {
    expect(mentionMatches(list.actors, query, list.me, first, only).map((a) => a.id)).toEqual(want);
  });
});
