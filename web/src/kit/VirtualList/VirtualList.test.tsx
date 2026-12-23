import { createRef } from 'react';
import { act, render, screen, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { VirtualList, type VirtualListHandle } from './VirtualList';

// jsdom lays nothing out: give every element a 340 x 400 box so the list has a window to fill.
const box = { clientHeight: 340, clientWidth: 400 };
const saved = Object.keys(box).map((k) => [k, Object.getOwnPropertyDescriptor(Element.prototype, k)] as const);
beforeAll(() => {
  for (const [k, n] of Object.entries(box)) Object.defineProperty(Element.prototype, k, { configurable: true, get: () => n });
});
afterAll(() => {
  for (const [k, d] of saved) if (d) Object.defineProperty(Element.prototype, k, d);
});

const items = Array.from({ length: 1000 }, (_, i) => ({ id: `t${i}`, title: `Task ${i}` }));

describe('VirtualList', () => {
  it('draws only the rows in view plus the overscan, keyed by id', () => {
    const onReachStart = vi.fn();
    render(
      <VirtualList
        items={items}
        getKey={(t) => t.id}
        estimateSize={34}
        label="Tasks"
        onReachStart={onReachStart}
        renderItem={(t) => <span>{t.title}</span>}
      />,
    );
    const rows = within(screen.getByRole('list', { name: 'Tasks' })).getAllByRole('listitem');
    expect(rows.length).toBeGreaterThan(5);
    expect(rows.length).toBeLessThan(30);
    expect(rows[0]?.textContent).toBe('Task 0');
    expect(screen.queryByText('Task 999')).toBeNull();
    expect(onReachStart).toHaveBeenCalled();
  });

  it('draws every row while the browser prints, and asks for no more of them', () => {
    const onReachEnd = vi.fn();
    render(<VirtualList items={items} getKey={(t) => t.id} estimateSize={34} label="Tasks" onReachEnd={onReachEnd} renderItem={(t) => <span>{t.title}</span>} />);
    const rows = () => within(screen.getByRole('list', { name: 'Tasks' })).getAllByRole('listitem').length;
    act(() => void window.dispatchEvent(new Event('beforeprint')));
    expect(rows()).toBe(1000);
    act(() => void window.dispatchEvent(new Event('afterprint')));
    expect(rows()).toBeLessThan(30);
    expect(onReachEnd).not.toHaveBeenCalled();
  });

  it('names its scroller, a timeline too: a chat left scrolled does not scroll the next page\'s list', () => {
    const list = (label: string, anchor: 'start' | 'end') => (
      <VirtualList items={items} getKey={(t) => t.id} estimateSize={34} anchor={anchor} label={label} renderItem={(t) => <span>{t.title}</span>} />
    );
    render(<>{list('Chat with Acme', 'end')}{list('Mail', 'start')}</>);
    const place = (name: string) => screen.getByRole('list', { name }).dataset['scrollRestorationId'];
    expect(place('Chat with Acme')).toBe('vl:Chat with Acme');
    expect(place('Mail')).toBe('vl:Mail');
  });
});

describe('a timeline', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('stays at its end when its window gets shorter or taller, and keeps its place when scrolled up', () => {
    // Every observer, with what it watches: a resize is told to the ones watching the scroller.
    const watching: { cb: ResizeObserverCallback; els: Element[] }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        els: Element[] = [];
        constructor(public cb: ResizeObserverCallback) {
          watching.push(this);
        }
        observe(el: Element) {
          this.els.push(el);
        }
        unobserve() {}
        disconnect() {
          this.els = [];
        }
      },
    );
    render(<VirtualList items={items.slice(0, 50)} getKey={(t) => t.id} estimateSize={34} anchor="end" role="log" label="Chat" renderItem={(t) => <span>{t.title}</span>} />);
    const log = screen.getByRole('log', { name: 'Chat' });
    let end = 1700;
    let h = 340;
    let top = 0;
    Object.defineProperty(log, 'clientHeight', { configurable: true, get: () => h });
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => end });
    Object.defineProperty(log, 'scrollTop', { configurable: true, get: () => top, set: (v: number) => (top = Math.max(0, Math.min(v, end - h))) });
    const resize = (to: number) => {
      h = to;
      top = Math.min(top, end - h);
      act(() => {
        for (const o of watching) if (o.els.includes(log)) o.cb([], o as unknown as ResizeObserver);
      });
    };

    top = end - 340;
    resize(300); // the asks over the box come back
    expect(top).toBe(end - 300);
    resize(340); // and go
    expect(top).toBe(end - 340);

    // its rows grow in the same frame as its window, told once: nobody scrolled, so it still follows its end
    end += 600;
    resize(380);
    expect(top).toBe(end - 380);

    top = 1000;
    resize(260);
    expect(top).toBe(1000);
    end += 600;
    resize(300);
    expect(top).toBe(1000);
  });

  it('stands at its end in the same paint as its rows are measured, before its own last scroll is told', async () => {
    const watching: { cb: ResizeObserverCallback; els: Set<Element> }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        els = new Set<Element>();
        constructor(public cb: ResizeObserverCallback) {
          watching.push(this);
        }
        observe(el: Element) {
          this.els.add(el);
        }
        unobserve(el: Element) {
          this.els.delete(el);
        }
        disconnect() {
          this.els.clear();
        }
      },
    );
    render(<VirtualList items={items.slice(0, 50)} getKey={(t) => t.id} estimateSize={34} measure anchor="end" role="log" label="Chat" renderItem={(t) => <span>{t.title}</span>} />);
    const log = screen.getByRole('log', { name: 'Chat' });
    const PAD = 24;
    const height = () => Math.max(340, parseFloat((log.firstElementChild as HTMLElement).style.height) + PAD);
    let top = height() - 340;
    const to = (v: number) => (top = Math.max(0, Math.min(v, height() - 340)));
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: height });
    Object.defineProperty(log, 'scrollTop', { configurable: true, get: () => top, set: to });
    log.scrollTo = ((o: ScrollToOptions) => to(o.top!)) as typeof log.scrollTo;
    // every drawn row turns out taller than its guess; the list's own observer is not told until the next frame
    const was = height();
    await act(async () => {
      for (const o of watching) {
        const rows = [...o.els].filter((el) => el.classList.contains('vl-item'));
        if (rows.length) o.cb(rows.map((target) => ({ target, borderBoxSize: [{ blockSize: 60, inlineSize: 400 }] }) as unknown as ResizeObserverEntry), o as unknown as ResizeObserver);
      }
    });
    expect(height()).toBeGreaterThan(was);
    expect(top).toBe(height() - 340);
  });

  it('lands on its true end when a long last message is measured late or a new one comes, unless scrolled up', () => {
    const watching: { cb: ResizeObserverCallback; els: Element[] }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        els: Element[] = [];
        constructor(public cb: ResizeObserverCallback) {
          watching.push(this);
        }
        observe(el: Element) {
          this.els.push(el);
        }
        unobserve() {}
        disconnect() {
          this.els = [];
        }
      },
    );
    // what its owner reads as it scrolls: Jump to latest, and the asks over the box
    const ref = createRef<VirtualListHandle>();
    let away = -1;
    render(<VirtualList ref={ref} onScroll={() => (away = ref.current!.fromEnd())} items={items.slice(0, 50)} getKey={(t) => t.id} estimateSize={34} anchor="end" role="log" label="Chat" renderItem={(t) => <span>{t.title}</span>} />);
    const log = screen.getByRole('log', { name: 'Chat' });
    const space = log.firstElementChild!;
    let end = 1700;
    let top = 0;
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => end });
    Object.defineProperty(log, 'scrollTop', { configurable: true, get: () => top, set: (v: number) => (top = Math.max(0, Math.min(v, end - 340))) });
    // the rows grow under the window: the spacer's height changes and the observers watching it are told
    const grow = (by: number) => {
      end += by;
      act(() => {
        for (const o of watching) if (o.els.includes(space)) o.cb([], o as unknown as ResizeObserver);
      });
    };

    // opened at the estimated end, then the last message measures 4000px taller than its guess
    top = end - 340;
    grow(4000);
    expect(top).toBe(end - 340);
    // a new message while at the end
    grow(120);
    expect(top).toBe(end - 340);

    // rows above grow and the browser tells the scroll before the resize: nobody left the end, so it still follows
    end += 600;
    act(() => void log.dispatchEvent(new Event('scroll')));
    expect(away).toBe(0);
    grow(200);
    expect(top).toBe(end - 340);

    // scrolled up to read: what comes in leaves the place alone
    top = 900;
    act(() => void log.dispatchEvent(new Event('scroll')));
    expect(away).toBe(end - 900 - 340);
    grow(300);
    expect(top).toBe(900);

    // back at the end, then scrolled up by hand just as rows grow: the hand wins
    top = end - 340;
    act(() => void log.dispatchEvent(new Event('scroll')));
    end += 100;
    top = 700;
    act(() => {
      log.dispatchEvent(new Event('wheel'));
      log.dispatchEvent(new Event('scroll'));
    });
    grow(50);
    expect(top).toBe(700);
    // back at the end, it follows again
    top = end - 340;
    act(() => void log.dispatchEvent(new Event('scroll')));
    grow(80);
    expect(top).toBe(end - 340);
  });

  describe('a row opened in place (unpin, then reveal)', () => {
    // a timeline 340px tall at its end; its last row, a folded run, sits 40px above the bottom with a 24px line
    const setup = () => {
      const watching: { cb: ResizeObserverCallback; els: Element[] }[] = [];
      vi.stubGlobal(
        'ResizeObserver',
        class {
          els: Element[] = [];
          constructor(public cb: ResizeObserverCallback) {
            watching.push(this);
          }
          observe(el: Element) {
            this.els.push(el);
          }
          unobserve() {}
          disconnect() {
            this.els = [];
          }
        },
      );
      const ref = createRef<VirtualListHandle>();
      render(<VirtualList ref={ref} items={items.slice(0, 50)} getKey={(t) => t.id} estimateSize={34} anchor="end" role="log" label="Chat" renderItem={(t) => <span>{t.title}</span>} />);
      const log = screen.getByRole('log', { name: 'Chat' });
      const space = log.firstElementChild!;
      const s = { end: 1700, top: 1700 - 340, rowH: 24 };
      const rowAt = s.end - 40; // where the run's line starts, in the content
      Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => s.end });
      Object.defineProperty(log, 'scrollTop', { configurable: true, get: () => s.top, set: (v: number) => (s.top = Math.max(0, Math.min(v, s.end - 340))) });
      log.scrollTo = ((o: ScrollToOptions) => {
        log.scrollTop = o.top ?? 0;
        log.dispatchEvent(new Event('scroll'));
      }) as typeof log.scrollTo;
      const row = [...log.querySelectorAll<HTMLElement>('.vl-item')].at(-1)!;
      row.getBoundingClientRect = () => ({ top: rowAt - s.top, bottom: rowAt - s.top + s.rowH, height: s.rowH }) as DOMRect;
      /** The rows under the window grow by `by` (the run's rows laid out under its line). */
      const grow = (by: number, rowGrows = true) => {
        s.end += by;
        if (rowGrows) s.rowH += by;
        act(() => {
          for (const o of watching) if (o.els.includes(space)) o.cb([], o as unknown as ResizeObserver);
        });
      };
      const scrolled = () => act(() => void log.dispatchEvent(new Event('scroll')));
      const lineTop = () => rowAt - s.top; // the run's line, in px from the window's top
      return { ref, row, s, grow, scrolled, lineTop };
    };

    it('opening the last run at the bottom shows its line and its first rows, not the end', () => {
      const { ref, row, grow, lineTop } = setup();
      act(() => ref.current!.unpin());
      grow(200); // 8 rows of 25px open under the line: 224px, it fits
      expect(lineTop()).toBe(300); // the end did not carry the line up
      act(() => ref.current!.reveal(row.dataset['key']!));
      // all of it in view: the line, and the rows under it to the bottom edge
      expect(lineTop()).toBe(340 - 224);
      expect(lineTop()).toBeGreaterThanOrEqual(0);
      expect(lineTop() + 24 + 25).toBeLessThanOrEqual(340); // the first opened row
    });

    it('a run taller than the window opens with its line at the top', () => {
      const { ref, row, grow, lineTop } = setup();
      act(() => ref.current!.unpin());
      grow(900);
      act(() => ref.current!.reveal(row.dataset['key']!));
      expect(lineTop()).toBe(0);
    });

    it('back at the end (their scroll), what comes in is followed again', () => {
      const { ref, s, grow, scrolled } = setup();
      act(() => ref.current!.unpin());
      grow(200);
      grow(60, false); // something comes in while it is unpinned and above the end: left alone
      expect(s.top).toBe(1360);
      s.top = s.end - 340;
      scrolled();
      grow(80, false);
      expect(s.top).toBe(s.end - 340);
    });

    it('a jump to a row already in view at the end still follows the end; one further up does not', () => {
      const { ref, s, grow } = setup();
      act(() => void ref.current!.scrollToKey('t49'));
      expect(s.top).toBe(s.end - 340);
      grow(120, false);
      expect(s.top).toBe(s.end - 340);
      act(() => void ref.current!.scrollToKey('t10'));
      const there = s.top;
      expect(there).toBeLessThan(s.end - 1000);
      grow(120, false);
      expect(s.top).toBe(there);
    });

    it('PageUp pressed on the page as rows grow leaves the end; the same key in a text box does not', () => {
      const { s, grow, scrolled } = setup();
      const box = document.body.appendChild(document.createElement('textarea'));
      const key = (on: Element) => on.dispatchEvent(new KeyboardEvent('keydown', { key: 'PageUp', bubbles: true }));
      key(box);
      s.end += 100;
      scrolled();
      grow(50, false);
      expect(s.top).toBe(s.end - 340);
      key(document.body);
      s.end += 100;
      s.top = 700;
      scrolled();
      grow(50, false);
      expect(s.top).toBe(700);
      box.remove();
    });

    it('going to the end (a send) after opening goes there and follows again', () => {
      const { ref, s, grow } = setup();
      act(() => ref.current!.unpin());
      grow(200);
      act(() => ref.current!.scrollToEnd());
      expect(s.top).toBe(s.end - 340);
      grow(120, false);
      expect(s.top).toBe(s.end - 340);
    });
  });
});
