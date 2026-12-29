import { describe, expect, it } from 'vitest';
import { TOPICS } from './stream';

// Read with node's fs, as pageKit.test.ts reads backend files: web's types leave node out.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
const eventsPy = fs.readFileSync(new URL('../../../backend/events.py', here), 'utf8');

describe('SSE TOPICS parity', () => {
  it('matches backend/events.py TOPICS in exact order and membership', () => {
    const body = eventsPy.match(/^TOPICS\s*=\s*\(([\s\S]*?)\)/m)?.[1];
    expect(body).toBeDefined();
    const backendTopics = [...(body ?? '').matchAll(/['"]([^'"]+)['"]/g)].map((m) => m[1]);
    expect([...TOPICS]).toEqual(backendTopics);
  });
});
