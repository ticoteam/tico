import { expect, it } from 'vitest';
import { GLYPHS, HUES, SHAPES } from './glyphs';
import { hashId, iconFor } from './rules';
import WORDS from './words.json';

// A thread's icon comes from words.json, first matching rule wins, else from its id: never a model, never random.

it('every words.json rule names a glyph the set draws', () => {
  for (const r of WORDS) expect(Object.keys(GLYPHS)).toContain(r.icon);
});

it('picks the first rule with a word in the text, plurals and case included', () => {
  expect(iconFor('Find FLIGHTS to Austin for the offsite', 'a')).toEqual({ glyph: 'plane', hue: 210 });
  // "fix" (bug) comes before "release" (rocket) in words.json: the earlier rule wins
  expect(iconFor('Fix the release notes', 'a').glyph).toBe('bug');
  expect(iconFor('Pay the invoices', 'a').glyph).toBe('money');
});

it('matches whole words only', () => {
  // "prefix" holds "fix", "shipping" holds "ship": neither is a word of the text
  const icon = iconFor('prefix shipping', 'some-id');
  expect(SHAPES).toContain(icon.glyph);
});

it('falls back to a shape and hue from the id, the same each time', () => {
  const a = iconFor('', '0193b6c2-7f00-7000-8000-000000000001');
  expect(SHAPES).toContain(a.glyph);
  expect(HUES).toContain(a.hue);
  expect(iconFor('nothing matches here', '0193b6c2-7f00-7000-8000-000000000001')).toEqual(a);
  expect(hashId('abc')).toBe(hashId('abc'));
});

it('spreads ids across the shapes', () => {
  const seen = new Set(Array.from({ length: 60 }, (_, i) => iconFor('', `thread-${i}`).glyph));
  expect(seen.size).toBe(SHAPES.length);
});
