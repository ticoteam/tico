import { describe, expect, it } from 'vitest';
import { createVitals, screenOf, type Reading } from './vitals';

describe('screenOf', () => {
  it('names a screen by its template alone, never an id, and nothing for one the server does not know', () => {
    expect(screenOf('/')).toBe('/home');
    expect(screenOf('/tasks/')).toBe('/tasks');
    expect(screenOf('/tasks/$pipeline/$task/$tab')).toBe('/tasks/:sub');
    expect(screenOf('/team/$who')).toBe('/team/:sub');
    expect(screenOf('/task/$task')).toBe('/task/:task');
    expect(screenOf('/threads/$thread')).toBe('/threads/:sub');
    expect(screenOf('/company/risk/disputes')).toBe('/company/:sub');
    expect(screenOf('/_dev/dot')).toBeNull();
    expect(screenOf('')).toBe('/home');
  });
});

describe('createVitals', () => {
  function rig() {
    const sent: Reading[][] = [];
    let t = 0;
    const v = createVitals((b) => sent.push(b), () => t);
    return { v, sent, at: (ms: number) => (t = ms) };
  }

  it('sends the first page largest paint for the screen landed on, and each visit slowest interaction under its screen', () => {
    const { v, sent, at } = rig();
    v.paint(800);
    v.screen('/'); // an old link the app moves on as it loads
    v.screen('/tasks/$pipeline');
    v.paint(1200.4);
    v.acted();
    v.paint(5000); // after the first act: not the first load any more
    at(100);
    v.interaction(90, 50);
    v.interaction(310, 60);
    v.screen('/tasks/$pipeline'); // its search changed: the same visit
    v.interaction(120, 100);
    at(200);
    v.screen('/team/$who');
    // the press that changed the screen, reported after the next paint: it counts for the screen it was made on
    v.interaction(400, 150);
    v.interaction(64, 250);
    expect(sent).toEqual([]);
    v.hidden();
    expect(sent).toEqual([
      [
        { metric: 'lcp', route: '/tasks/:sub', ms: 1200 },
        { metric: 'inp', route: '/tasks/:sub', ms: 400 },
        { metric: 'inp', route: '/team/:sub', ms: 64 },
      ],
    ]);
    v.hidden();
    expect(sent).toHaveLength(1);
  });

  it('sends no largest paint for a page that opened hidden', () => {
    const { v, sent } = rig();
    v.unseen();
    v.paint(9000);
    v.screen('/calendar');
    v.hidden();
    expect(sent).toEqual([]);
  });

  it('keeps nothing for an unknown screen, caps a reading, sends at most twenty a request, and sends on a screen change a minute on', () => {
    const { v, sent, at } = rig();
    v.screen('/_dev/kinds');
    v.interaction(500, 0);
    at(1);
    v.screen('/calendar');
    v.interaction(90_000, 2);
    at(10_000);
    v.screen('/roadmap');
    v.interaction(50, 10_001);
    at(20_000);
    v.screen('/calendar');
    // a screen change sends only a minute after the last send
    expect(sent).toEqual([]);
    expect(v.pending()).toBe(1);
    at(61_000);
    v.screen('/roadmap');
    expect(sent).toEqual([[{ metric: 'inp', route: '/calendar', ms: 60_000 }, { metric: 'inp', route: '/roadmap', ms: 50 }]]);
    for (let i = 0; i < 22; i++) {
      at(70_000 + i * 10);
      v.screen(i % 2 ? '/calendar' : '/roadmap');
      v.interaction(40 + i, 70_000 + i * 10 + 1);
    }
    expect(sent.slice(1).map((b) => b.length)).toEqual([20]);
  });
});
