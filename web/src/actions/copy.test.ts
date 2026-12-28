import { describe, expect, it } from 'vitest';
import { SECTIONS } from '@/shell/desk/model';
import { pages } from './copy';

/* Go to a page lists every page the menu has, named as its strip names it, so the two cannot drift. */
describe('the menu pages', () => {
  it('holds every section by its name and each of its other pages as "Section, Page"', () => {
    const byPath = new Map(pages);
    for (const s of SECTIONS) {
      expect(byPath.get(s.to)).toBe(s.label);
      for (const p of s.pages) if (p.to !== s.to) expect(byPath.get(p.to)).toBe(`${s.label}, ${p.label}`);
    }
    expect(byPath.get('/rules')).toBe('Alignment, Rules');
    expect(byPath.get('/threads/mail')).toBe('Mail');
    expect(new Set(pages.map(([p]) => p)).size).toBe(pages.length);
  });
});
