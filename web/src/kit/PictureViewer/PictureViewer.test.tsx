import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { act } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { PictureViewer, type Picture } from './PictureViewer';

const PICS: Picture[] = [
  { src: '/api/v2/files/a', name: 'Front.png' },
  { src: 'https://elsewhere.test/x.png', name: 'Outside.png' },
  { src: '/api/v2/files/b', name: 'Back.png', download: '/api/v2/files/b?download=1' },
];

function Harness({ start = 0 }: { start?: number | null }) {
  const [at, setAt] = useState<number | null>(start);
  return (
    <>
      <span data-testid="at">{String(at)}</span>
      <button type="button" onClick={() => setAt(0)}>
        Reopen
      </button>
      <PictureViewer pictures={PICS} at={at} onAtChange={setAt} />
    </>
  );
}

describe('PictureViewer', () => {
  it('shows only the app’s own pictures, walks them with the arrow keys and offers the download', async () => {
    render(<Harness />);
    const dialog = await screen.findByRole('dialog', { name: 'Front.png' });
    expect(screen.getByRole('img', { name: 'Front.png' }).getAttribute('src')).toBe('/api/v2/files/a');
    expect(screen.getByText('1 of 2')).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'Outside.png' })).toBeNull();

    fireEvent.keyDown(dialog, { key: 'ArrowRight' });
    expect(await screen.findByRole('img', { name: 'Back.png' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Download' }).getAttribute('href')).toBe('/api/v2/files/b?download=1');

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' });
    expect(await screen.findByRole('img', { name: 'Front.png' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Previous' }));
    expect(await screen.findByRole('img', { name: 'Back.png' })).toBeTruthy();
  });

  it('closes on Escape', async () => {
    render(<Harness />);
    const dialog = await screen.findByRole('dialog');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.getByTestId('at').textContent).toBe('null');
  });

  it('zooms with its buttons, opens the next picture at fit, and swipes only at fit', async () => {
    render(<Harness />);
    const front = await screen.findByRole('img', { name: 'Front.png' });
    const stage = front.parentElement!;
    expect((screen.getByRole('button', { name: 'Zoom out' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    expect(front.style.transform).toContain('scale(1.5)');

    // zoomed in, a swipe pans instead of walking the set
    const swipe = (el: Element, dx: number) => {
      fireEvent.pointerDown(el, { pointerId: 1, pointerType: 'touch', clientX: 200, clientY: 100 });
      fireEvent.pointerMove(el, { pointerId: 1, pointerType: 'touch', clientX: 200 + dx, clientY: 100 });
      fireEvent.pointerUp(el, { pointerId: 1, pointerType: 'touch', clientX: 200 + dx, clientY: 100 });
    };
    swipe(stage, -120);
    expect(screen.getByTestId('at').textContent).toBe('0');

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' });
    const back = await screen.findByRole('img', { name: 'Back.png' });
    expect(back.style.transform).toBe('');

    swipe(back.parentElement!, -120);
    expect(screen.getByTestId('at').textContent).toBe('0');
    expect(await screen.findByRole('img', { name: 'Front.png' })).toBeTruthy();
  });

  it('opens a picture at fit again after another one, and after closing', async () => {
    render(<Harness />);
    const zoomIn = () => fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    zoomIn();
    expect((await screen.findByRole('img', { name: 'Front.png' })).style.transform).toContain('scale(1.5)');
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' });
    await screen.findByRole('img', { name: 'Back.png' });
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowLeft' });
    expect((await screen.findByRole('img', { name: 'Front.png' })).style.transform).toBe('');
    zoomIn();
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Reopen' }));
    expect((await screen.findByRole('img', { name: 'Front.png' })).style.transform).toBe('');
  });

  it('ends a pinch under way when the picture area changes size, and stays at fit', async () => {
    let fire: (sizes: [number, number]) => void = () => {};
    const seen: Element[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(cb: (entries: { target: Element; contentRect: { width: number; height: number } }[]) => void) {
          fire = ([width, height]) => cb(seen.map((target) => ({ target, contentRect: { width, height } })));
        }
        observe(el: Element) {
          seen.push(el);
        }
        disconnect() {}
      },
    );
    try {
      render(<Harness />);
      const front = await screen.findByRole('img', { name: 'Front.png' });
      const stage = front.parentElement!;
      act(() => fire([800, 600]));
      fireEvent.pointerDown(stage, { pointerId: 1, pointerType: 'touch', clientX: 100, clientY: 100 });
      fireEvent.pointerDown(stage, { pointerId: 2, pointerType: 'touch', clientX: 200, clientY: 100 });
      fireEvent.pointerMove(stage, { pointerId: 2, pointerType: 'touch', clientX: 400, clientY: 100 });
      expect(front.style.transform).toContain('scale(');
      act(() => fire([390, 844]));
      expect(front.style.transform).toBe('');
      fireEvent.pointerMove(stage, { pointerId: 2, pointerType: 'touch', clientX: 500, clientY: 100 });
      expect(front.style.transform).toBe('');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('draws nothing while closed', () => {
    render(<Harness start={null} />);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('closes on a non-drag mouse click on the backdrop at fit, but not when zoomed or dragged', async () => {
    render(<Harness />);
    const front = await screen.findByRole('img', { name: 'Front.png' });
    const stage = front.parentElement!;

    // Drag on backdrop at fit -> must not close
    fireEvent.pointerDown(stage, { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerMove(stage, { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 40, clientY: 20 });
    fireEvent.pointerUp(stage, { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 40, clientY: 20 });
    expect(screen.getByTestId('at').textContent).toBe('0');

    // Click on backdrop while zoomed -> must not close
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    fireEvent.pointerDown(stage, { pointerId: 2, pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerUp(stage, { pointerId: 2, pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    expect(screen.getByTestId('at').textContent).toBe('0');

    // Return to fit, then click on backdrop -> closes
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }));
    fireEvent.pointerDown(stage, { pointerId: 3, pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerUp(stage, { pointerId: 3, pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    expect(screen.getByTestId('at').textContent).toBe('null');
  });
  it('closes on a finger tap on the dim beside the picture at fit; a tap on the picture or a zoomed one stays open', async () => {
    render(<Harness />);
    const front = await screen.findByRole('img', { name: 'Front.png' });
    const stage = front.parentElement!;
    const tap = (el: Element, id: number) => {
      fireEvent.pointerDown(el, { pointerId: id, pointerType: 'touch', clientX: 20, clientY: 20 });
      fireEvent.pointerUp(el, { pointerId: id, pointerType: 'touch', clientX: 20, clientY: 20 });
    };

    // a tap on the picture itself waits for a second tap (double-tap zoom), never closes
    tap(front, 1);
    expect(screen.getByTestId('at').textContent).toBe('0');

    // zoomed in, the stage beside the picture pans and double-taps: a tap there keeps it open
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    tap(stage, 2);
    expect(screen.getByTestId('at').textContent).toBe('0');

    // at fit, a tap on the dim beside the picture closes it, as a mouse click there does
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }));
    tap(stage, 3);
    expect(screen.getByTestId('at').textContent).toBe('null');
  });
});
