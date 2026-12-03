import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Frame, foldSheet } from './Frame';
import { Sheet, SheetHead } from './Sheet';

/* Tico drawn in to its bar: the Dot is one button that opens Tico, what waits on you sits under it, and a fold the
   person clicks runs fast; one from the keyboard snaps. */
const level = vi.hoisted(() => ({ now: 'off' as 'off' | 'more' }));
vi.mock('@/motion', () => ({ motionLevel: () => level.now }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dw" aria-hidden="true" /> }));
vi.mock('@/tico/power', () => ({ useTicoPower: () => undefined }));
vi.mock('@/shell/phone', () => ({ PhoneCards: () => <div>cards</div> }));

const resize = (w: number) =>
  act(() => {
    Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
    window.dispatchEvent(new Event('resize'));
  });
const slots = {
  tico: <Sheet kind="tico" label="Tico" />,
  menu: <nav className="pane nav" aria-label="Main" />,
  page: <Sheet kind="page" label="Tasks" />,
};
/* Tico with its head: something in it to fade in, and its own fold button */
const headed = (
  <Sheet kind="tico" label="Tico">
    <SheetHead kind="tico" title="Tico" />
  </Sheet>
);
const ticoWidth = () => screen.getByRole('separator', { name: 'Resize Tico' }).getAttribute('aria-valuenow');

beforeEach(() => {
  localStorage.clear();
  level.now = 'off';
  resize(1440);
});
afterEach(() => {
  delete (Element.prototype as { animate?: unknown }).animate;
});

describe('Tico drawn in to its edge', () => {
  it('is one button, Open Tico, with the Dot drawn inside it; pressing anywhere on it opens Tico', () => {
    render(<Frame {...slots} arrangement="page" />);
    act(() => foldSheet('tico', true));
    expect(screen.queryByRole('separator', { name: 'Resize Tico' })).toBeNull();

    const edge = screen.getByRole('button', { name: 'Open Tico' });
    expect(edge.tagName).toBe('BUTTON'); // a native button: Enter and Space press it
    expect(screen.getAllByRole('button', { name: 'Open Tico' })).toHaveLength(1);
    expect(within(edge).queryAllByRole('button')).toHaveLength(0); // nothing pressable of its own inside
    const dot = edge.querySelector('.dw');
    expect(dot?.getAttribute('aria-hidden')).toBe('true');
    // Tico's sheet stays drawn under its edge, out of reach until it opens; it never moves above the menu
    const place = document.querySelector<HTMLElement>('[data-sheet="tico"]')!;
    expect(place.hasAttribute('inert')).toBe(true);
    expect(Number(place.style.zIndex)).toBeGreaterThan(Number(document.querySelector<HTMLElement>('[data-sheet="menu"]')!.style.zIndex));

    fireEvent.click(dot as Element); // a press on the Dot, or anywhere on the edge, opens it
    expect(ticoWidth()).toBe('450');
    expect(screen.queryByRole('button', { name: 'Open Tico' })).toBeNull();
    expect(place.hasAttribute('inert')).toBe(false);
  });

  it('keeps what waits on you under its Dot, beside the Dot rather than inside it: a face opens its own thing, not Tico', () => {
    const task = vi.fn();
    render(<Frame {...slots} arrangement="page" turns={<button type="button" onClick={task}>Bulk edit stock</button>} />);
    expect(screen.queryByRole('button', { name: 'Bulk edit stock' })).toBeNull(); // open, Tico's own head lists them
    act(() => foldSheet('tico', true));
    const dot = screen.getByRole('button', { name: 'Open Tico' });
    const face = screen.getByRole('button', { name: 'Bulk edit stock' });
    expect(dot.contains(face)).toBe(false);
    expect(dot.compareDocumentPosition(face) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy(); // under the Dot
    fireEvent.click(face);
    expect(task).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: 'Open Tico' })).toBeTruthy(); // Tico stays folded
    // a press on the bar itself, off the Dot and the faces, opens Tico as its edge did
    fireEvent.click(document.querySelector('.shell-bar-tico')!);
    expect(ticoWidth()).toBe('450');
  });

  it('draws in and opens about three times faster than a change of arrangement (200ms, not 620)', () => {
    level.now = 'more';
    const calls: { keys: Keyframe[]; opts: KeyframeAnimationOptions }[] = [];
    Element.prototype.animate = function (keys: Keyframe[], opts: KeyframeAnimationOptions) {
      calls.push({ keys, opts });
      return { finished: Promise.resolve() } as unknown as Animation;
    } as typeof Element.prototype.animate;

    render(<Frame {...slots} tico={headed} arrangement="page" />);
    act(() => foldSheet('tico', true));
    const slides = () => calls.filter(c => String(c.keys[0]?.transform).startsWith('translateX'));
    expect(slides().length).toBeGreaterThan(0);
    expect(slides().every(c => c.opts.duration === 200)).toBe(true);

    calls.length = 0;
    fireEvent.click(screen.getByRole('button', { name: 'Open Tico' }), { detail: 1 }); // a pointer's click counts 1
    expect(slides().length).toBeGreaterThan(0);
    expect(slides().every(c => c.opts.duration === 200)).toBe(true);
    const fades = calls.filter(c => c.keys[0]?.opacity === 0);
    expect(fades.length).toBeGreaterThan(0);
    expect(fades.every(c => Number(c.opts.duration) <= 120)).toBe(true);
    // eased out, never in: the slides and the fades on the one curve
    expect([...slides(), ...fades].every(c => c.opts.easing === 'cubic-bezier(.23,1,.32,1)')).toBe(true);
  });

  it('snaps a fold pressed from the keyboard too: Enter on a resize handle, Enter or Space on a fold or bar button', () => {
    level.now = 'more';
    const calls: Keyframe[][] = [];
    Element.prototype.animate = function (keys: Keyframe[]) {
      calls.push(keys);
      return { finished: Promise.resolve() } as unknown as Animation;
    } as typeof Element.prototype.animate;
    const shut = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!.dataset.shut;

    render(<Frame {...slots} tico={headed} arrangement="page" />);
    fireEvent.keyDown(screen.getByRole('separator', { name: 'Resize Tico' }), { key: 'Enter' });
    expect(shut('tico')).toBe('true');
    // Enter or Space on a native button clicks it with no count (detail 0)
    fireEvent.click(screen.getByRole('button', { name: 'Open Tico' }), { detail: 0 });
    expect(shut('tico')).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: 'Fold Tico' }), { detail: 0 });
    expect(shut('tico')).toBe('true');
    expect(calls).toEqual([]);
  });

  it('snaps a fold from the keyboard ([, Cmd+J): done a hundred times a day, it does not animate', () => {
    level.now = 'more';
    const calls: Keyframe[][] = [];
    Element.prototype.animate = function (keys: Keyframe[]) {
      calls.push(keys);
      return { finished: Promise.resolve() } as unknown as Animation;
    } as typeof Element.prototype.animate;

    render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(document.body, { key: '[' });
    expect(document.querySelector<HTMLElement>('[data-sheet="menu"]')!.dataset.shut).toBe('true');
    fireEvent.keyDown(document.body, { key: '[' });
    expect(document.querySelector<HTMLElement>('[data-sheet="menu"]')!.dataset.shut).toBeUndefined();
    expect(calls).toEqual([]);
  });
});
