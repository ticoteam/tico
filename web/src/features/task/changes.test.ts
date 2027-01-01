import { describe, expect, it, vi } from 'vitest';
import { diffWords, frameDoc, markChanges, parsePage, type Op } from './changes';

/** The words an edit keeps, removes and adds, read back from its ops. */
function apply(a: string[], b: string[], ops: Op[]) {
  let i = 0;
  let j = 0;
  const older: string[] = [];
  const newer: string[] = [];
  for (const op of ops) {
    if (op !== 2) older.push(a[i++]!);
    if (op !== 1) newer.push(b[j++]!);
  }
  return { older, newer };
}

describe('a page against an older version', () => {
  it('finds the shortest edit between two runs of words', () => {
    const a = 'the quick brown fox jumps over the dog'.split(' ');
    const b = 'the slow brown fox leaps over the lazy dog'.split(' ');
    const ops = diffWords(a, b);
    expect(apply(a, b, ops)).toEqual({ older: a, newer: b });
    // quick → slow, jumps → leaps, + lazy: five words changed, no more.
    expect(ops.filter((o) => o !== 0)).toHaveLength(5);
    expect(diffWords([], ['a'])).toEqual([2]);
    expect(diffWords(['a'], [])).toEqual([1]);
    expect(diffWords(['a', 'b'], ['a', 'b'])).toEqual([0, 0]);
  });

  it('marks what was added and removed in the newer page, and counts each change once', () => {
    const older = parsePage('<h1>Sign in</h1><p>Sign in with your email.</p><p>Then choose a team.</p>');
    const newer = parsePage('<h1>Sign in</h1><p>Sign in with your email or phone.</p><p>Then pick a team.</p><img src="data:image/png;base64,AA==">');
    const n = markChanges(older, newer);
    // "email." → "email or phone.", "choose" → "pick", and the new picture.
    expect(n).toBe(3);
    expect([...newer.querySelectorAll('ins')].map((x) => x.textContent)).toEqual(['email or phone.', 'pick']);
    expect([...newer.querySelectorAll('del')].map((x) => x.textContent)).toEqual(['email.', 'choose']);
    expect(newer.querySelectorAll('[data-tico-chg]')).toHaveLength(3);
    expect(newer.querySelector('h1')?.hasAttribute('data-tico-changed')).toBe(false);
    expect(newer.querySelector('img')?.hasAttribute('data-tico-new')).toBe(true);
    expect(newer.body.textContent).toContain('Sign in with your');
  });

  it('frames a page with nothing from outside and links that open a new tab', () => {
    const doc = parsePage('<meta http-equiv="refresh" content="0;url=https://example.com"><a href="https://example.com">Out</a><iframe src="https://example.com"></iframe>');
    const html = frameDoc(doc, true);
    expect(html.startsWith('<!DOCTYPE html>')).toBe(true);
    expect(html).toContain("default-src 'none'");
    expect(html).not.toContain('http-equiv="refresh"');
    expect(html).not.toContain('<iframe');
    expect(html).toContain('target="_blank"');
    expect(html).toMatch(/<script nonce="[a-z0-9]+">/);
  });

  it('omits script injection and locks script-src to none when both marked and escape are false', () => {
    const doc = parsePage('<h1>Plain page</h1><script>alert(1)</script>');
    const html = frameDoc(doc, false, false);
    expect(html).toContain("script-src 'none'");
    expect(html).not.toContain('<script');
  });

  it('defers sized screenshots but keeps explicit loading choices and unsized images intact', () => {
    const doc = parsePage(
      '<img width="1179" height="2556" loading="eager"><img width="1179" height="2556"><img width="1179"><img>',
    );
    const report = parsePage(frameDoc(doc));
    expect([...report.images].map((img) => img.getAttribute('loading'))).toEqual(['eager', 'lazy', null, null]);
  });

  it('reads a Markdown version as its text', () => {
    const doc = parsePage('# Title\n\n<b>not markup</b>', true);
    expect(doc.querySelector('pre')?.textContent).toBe('# Title\n\n<b>not markup</b>');
    expect(doc.querySelector('b')).toBeNull();
  });

  it('hardens frameDoc against scripts, base, link, non-refresh meta http-equiv, SVG href/xlink:href, and unsafe link protocols', () => {
    const spy = vi.spyOn(crypto, 'getRandomValues');
    try {
      const doc = parsePage(
        '<base href="https://evil.test/">' +
        '<link rel="stylesheet" href="https://evil.test/a.css">' +
        '<meta http-equiv="Content-Security-Policy" content="default-src *">' +
        '<meta http-equiv="set-cookie" content="a=1">' +
        '<script>alert(1)</script>' +
        '<a id="js" href="  JaVa\tScRiPt:alert(1)">JS</a>' +
        '<a id="data" href="data:text/html,<script>alert(1)</script>">Data</a>' +
        '<a id="vbs" href="vbscript:msgbox(1)">VBS</a>' +
        '<area id="area-js" href="javascript:alert(2)">' +
        '<a id="ok" href="https://example.com">Safe</a>' +
        '<a id="frag" href="#top">Top</a>' +
        '<svg><a id="svg-a" href="javascript:alert(3)" xlink:href="javascript:alert(4)">x</a><use id="svg-u" href="https://evil.test/s.svg#x" xlink:href="#y"></use></svg>',
      );
      const html = frameDoc(doc, true);
      expect(spy).toHaveBeenCalled();
      const parsed = new DOMParser().parseFromString(html, 'text/html');
      // Only our own stepping script exists, never the document's <script>
      const scripts = [...parsed.querySelectorAll('script')];
      expect(scripts).toHaveLength(1);
      expect(scripts[0]!.textContent).not.toContain('alert(1)');
      expect(parsed.querySelector('base')).toBeNull();
      expect(parsed.querySelector('link')).toBeNull();
      // Only our own CSP meta http-equiv exists
      const metas = [...parsed.querySelectorAll('meta[http-equiv]')];
      expect(metas).toHaveLength(1);
      const csp = metas[0]!.getAttribute('content') ?? '';
      expect(csp).toContain("base-uri 'none'");
      expect(csp).toContain("form-action 'none'");
      // Unsafe hrefs stripped, safe ones kept
      expect(parsed.getElementById('js')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('data')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('vbs')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('area-js')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('ok')?.getAttribute('href')).toBe('https://example.com');
      expect(parsed.getElementById('frag')?.getAttribute('href')).toBe('#top');
      // SVG href and xlink:href stripped
      expect(parsed.getElementById('svg-a')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('svg-a')?.getAttribute('xlink:href')).toBeNull();
      expect(parsed.getElementById('svg-u')?.getAttribute('href')).toBeNull();
      expect(parsed.getElementById('svg-u')?.getAttribute('xlink:href')).toBeNull();
    } finally {
      spy.mockRestore();
    }
  });
});
