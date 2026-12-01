import { describe, expect, it } from 'vitest';
import { stripTitleTags } from './titleTags';

describe('stripTitleTags', () => {
  it('drops leading (…) tags and one separator after them', () => {
    expect(stripTitleTags('(B) (SHIP ASAP) - Fix login')).toBe('Fix login');
    expect(stripTitleTags('(B): Fix login')).toBe('Fix login');
  });

  it('drops a leading robot and the tags after it, with an en dash', () => {
    expect(stripTitleTags('🤖 (F) (CA) – Add maps')).toBe('Add maps');
  });

  it('keeps a [ID] prefix, which is part of the name', () => {
    expect(stripTitleTags('(B) [SEC-004] Remove credentials')).toBe('[SEC-004] Remove credentials');
    expect(stripTitleTags('[SEC-004] Remove credentials')).toBe('[SEC-004] Remove credentials');
  });

  it('keeps the title as it is when nothing else would be left', () => {
    expect(stripTitleTags('(B)')).toBe('(B)');
    expect(stripTitleTags('(B) (CA) -')).toBe('(B) (CA) -');
  });

  it('keeps words in leading brackets: only short upper-case code tags are filing marks', () => {
    expect(stripTitleTags('(Do not deploy) Publish the release')).toBe('(Do not deploy) Publish the release');
    expect(stripTitleTags('(P0) Fix login')).toBe('Fix login');
    expect(stripTitleTags('(B) (draft) Fix login')).toBe('(draft) Fix login');
  });

  it('leaves a plain title alone, tags in the middle and a leading dash included', () => {
    expect(stripTitleTags('Fix login')).toBe('Fix login');
    expect(stripTitleTags('Fix login (B)')).toBe('Fix login (B)');
    expect(stripTitleTags('- Fix login')).toBe('- Fix login');
  });
});
