import { act, fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { Swipe, useSwipeGuard, type SwipeSide } from './Swipe';

/* A swipe does its side once the finger lets go far enough, never on a short one, a scroll or a mouse drag; a side
   with nothing springs back. The row stays muted until the work answers, and the click that ends a swipe opens
   nothing. A desktop has the same two as buttons on the row. */

const side = (label: string, run: () => Promise<unknown> = async () => undefined): SwipeSide => ({ label, name: `Do ${label}`, icon: 'arrow', run: vi.fn(run) });

const swipe = (el: Element, dx: number, { pointerType = 'touch', dy = 0 } = {}) => {
  const at = { pointerId: 1, pointerType, isPrimary: true, clientY: 100 };
  fireEvent.pointerDown(el, { ...at, clientX: 200 });
  fireEvent.pointerMove(el, { ...at, clientX: 200 + dx / 2, clientY: 100 + dy });
  fireEvent.pointerMove(el, { ...at, clientX: 200 + dx, clientY: 100 + dy });
  fireEvent.pointerUp(el, { ...at, clientX: 200 + dx, clientY: 100 + dy });
};

function row(props: { left?: SwipeSide; right?: SwipeSide; buttons?: boolean }, open = vi.fn()) {
  render(
    <Swipe {...props}>
      <a href="#t" onClick={open}>
        Ship the export
      </a>
    </Swipe>,
  );
  return { link: screen.getByText('Ship the export'), open };
}

describe('Swipe', () => {
  it('runs a side past the line, muted until it answers, and the click that ends it opens nothing', async () => {
    let answer!: () => void;
    const right = side('Bot QA', () => new Promise<void>((done) => (answer = done)));
    const { link, open } = row({ right });
    swipe(link, 140);
    // the finger's own click (detail 1) ends the swipe
    fireEvent.click(link, { detail: 1 });
    expect(open).not.toHaveBeenCalled();
    expect(right.run).toHaveBeenCalledOnce();
    const box = link.closest('.sw')!;
    expect(box.getAttribute('aria-busy')).toBe('true');
    // a second swipe while it waits does nothing
    swipe(link, 140);
    expect(right.run).toHaveBeenCalledOnce();
    await act(async () => answer());
    expect(box.getAttribute('aria-busy')).toBeNull();
    // a plain tap still opens the row
    fireEvent.pointerDown(link, { pointerId: 2, pointerType: 'touch', isPrimary: true, clientX: 200, clientY: 100 });
    fireEvent.pointerUp(link, { pointerId: 2, pointerType: 'touch', isPrimary: true, clientX: 200, clientY: 100 });
    fireEvent.click(link, { detail: 1 });
    expect(open).toHaveBeenCalledOnce();
  });

  it('does nothing on a short swipe, a scroll, a mouse drag or a side with nothing (it springs back)', () => {
    const right = side('Done');
    const { link } = row({ right });
    swipe(link, 40);
    swipe(link, 140, { dy: 200 });
    swipe(link, 140, { pointerType: 'mouse' });
    // left has nothing here, as the first stage's back
    swipe(link, -200);
    expect(right.run).not.toHaveBeenCalled();
    expect((link.closest('.sw-row') as HTMLElement).style.transform).toBe('');
  });

  it('gives a desktop the same two as buttons, and none when the row has its own', () => {
    const left = side('In progress');
    const right = side('Bot QA');
    row({ left, right });
    fireEvent.click(screen.getByRole('button', { name: 'Do In progress' }));
    expect(left.run).toHaveBeenCalledOnce();
    expect(right.run).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Do Bot QA' })).toBeTruthy();
  });

  it('hides its buttons with buttons off, and still swipes', () => {
    const right = side('Unsnooze');
    const { link } = row({ right, buttons: false });
    expect(screen.queryByRole('button')).toBeNull();
    swipe(link, 140);
    expect(right.run).toHaveBeenCalledOnce();
  });

  it('never swallows a keyboard or assistive press (a click with no detail), even right after a swipe', () => {
    const right = side('Bot QA');
    const { link, open } = row({ right });
    swipe(link, 140);
    fireEvent.click(link, { detail: 0 });
    expect(open).toHaveBeenCalledOnce();
  });

  it('a second finger neither ends nor restarts the swipe, and the first one’s cancel puts the row back', () => {
    const right = side('Bot QA');
    const { link } = row({ right });
    const box = link.closest('.sw-row') as HTMLElement;
    const one = { pointerId: 1, pointerType: 'touch', isPrimary: true, clientY: 100 };
    const two = { pointerId: 2, pointerType: 'touch', isPrimary: false, clientY: 100 };
    fireEvent.pointerDown(link, { ...one, clientX: 200 });
    fireEvent.pointerMove(link, { ...one, clientX: 260 });
    fireEvent.pointerDown(link, { ...two, clientX: 100 });
    fireEvent.pointerUp(link, { ...two, clientX: 100 });
    fireEvent.pointerCancel(link, { ...two, clientX: 100 });
    // still following the first finger
    expect(box.style.transform).toBe('translateX(60px)');
    fireEvent.pointerMove(link, { ...one, clientX: 340 });
    fireEvent.pointerUp(link, { ...one, clientX: 340 });
    expect(right.run).toHaveBeenCalledOnce();
    expect(box.style.transform).toBe('');

    // the row's own capture lost: back in place, and letting go sends nothing
    fireEvent.pointerDown(link, { ...one, clientX: 200 });
    fireEvent.pointerMove(link, { ...one, clientX: 260 });
    fireEvent.lostPointerCapture(link.closest('.sw-clip')!, { ...one, clientX: 260 });
    expect(box.style.transform).toBe('');
    fireEvent.pointerUp(link, { ...one, clientX: 400 });
    expect(right.run).toHaveBeenCalledOnce();
  });

  it('shares one guard with a button of the row’s own: while one runs, neither starts another', async () => {
    let answer!: () => void;
    const right = side('Unsnooze', () => new Promise<void>((done) => (answer = done)));
    function Own() {
      const guard = useSwipeGuard();
      return (
        <>
          <Swipe right={right} buttons={false} guard={guard}>
            <a href="#t">Ship the export</a>
          </Swipe>
          {/* never disabled here: the guard alone must refuse a second start */}
          <button type="button" aria-busy={guard.busy} onClick={() => void guard.go(right.run)}>
            Unsnooze
          </button>
        </>
      );
    }
    render(<Own />);
    const link = screen.getByText('Ship the export');
    swipe(link, 140);
    const button = screen.getByRole('button', { name: 'Unsnooze' });
    expect(button.getAttribute('aria-busy')).toBe('true');
    fireEvent.click(button);
    fireEvent.click(button);
    swipe(link, 140);
    expect(right.run).toHaveBeenCalledOnce();
    await act(async () => answer());
    expect(button.getAttribute('aria-busy')).toBe('false');
    // free again: the button starts it
    fireEvent.click(button);
    expect(right.run).toHaveBeenCalledTimes(2);
  });

  it('keeps its buttons in the tab order outside the row link, and only the buttons take a press', () => {
    row({ left: side('In progress'), right: side('Bot QA') });
    const acts = screen.getByRole('button', { name: 'Do Bot QA' }).parentElement!;
    expect(acts.classList.contains('sw-acts')).toBe(true);
    expect(acts.closest('a')).toBeNull();
    expect(acts.closest('.sw-clip')).toBeNull();
    expect(screen.getByRole('button', { name: 'Do In progress' }).tabIndex).toBe(0);
  });

  it('a touch on the row’s link keeps swiping when the swipe takes the link’s capture (its lostpointercapture bubbles up)', () => {
    const right = side('Bot QA');
    const { link } = row({ right });
    const one = { pointerId: 1, pointerType: 'touch', isPrimary: true, clientY: 100 };
    fireEvent.pointerDown(link, { ...one, clientX: 200 });
    fireEvent.pointerMove(link, { ...one, clientX: 260 });
    // a touchscreen captured the finger on the link; the row taking it fires the link's own loss
    fireEvent.lostPointerCapture(link, { ...one, clientX: 260 });
    expect((link.closest('.sw-row') as HTMLElement).style.transform).toBe('translateX(60px)');
    fireEvent.pointerMove(link, { ...one, clientX: 340 });
    fireEvent.pointerUp(link, { ...one, clientX: 340 });
    expect(right.run).toHaveBeenCalledOnce();
  });

  it('letting go sends the side as the row was drawn when the finger went down, not a redraw’s since', async () => {
    const before = side('Bot QA');
    const after = side('Bot QA');
    const draw = (right: SwipeSide) => (
      <Swipe right={right}>
        <a href="#t">Ship the export</a>
      </Swipe>
    );
    const { rerender } = render(draw(before));
    const link = screen.getByText('Ship the export');
    const one = { pointerId: 1, pointerType: 'touch', isPrimary: true, clientY: 100 };
    fireEvent.pointerDown(link, { ...one, clientX: 200 });
    fireEvent.pointerMove(link, { ...one, clientX: 260 });
    // the task changed on the stream mid-swipe: the row draws with a newer version
    rerender(draw(after));
    fireEvent.pointerMove(link, { ...one, clientX: 340 });
    fireEvent.pointerUp(link, { ...one, clientX: 340 });
    expect(before.run).toHaveBeenCalledOnce();
    expect(after.run).not.toHaveBeenCalled();
    await act(async () => undefined);
    // a button press after it is the row as drawn now
    fireEvent.click(screen.getByRole('button', { name: 'Do Bot QA' }));
    expect(after.run).toHaveBeenCalledOnce();
  });
});
