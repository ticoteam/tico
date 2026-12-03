import { afterEach, describe, expect, it, vi } from 'vitest';
import { laser, LASER } from './laser';

/* The laser lands on what it aims at: its splash and `onHit` come as the draw ends, and not at all when the target
   went while it drew. */

const placed = (x: number) => {
  const el = document.createElement('i');
  el.getBoundingClientRect = () => ({ x, y: 10, left: x, top: 10, right: x + 10, bottom: 20, width: 10, height: 10, toJSON: () => ({}) }) as DOMRect;
  document.body.appendChild(el);
  return el;
};

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = '';
});

describe('laser', () => {
  it('lands as the draw ends: onHit, then a splash at the target', () => {
    vi.useFakeTimers();
    const onHit = vi.fn();
    laser(placed(0), placed(200), { onHit });
    expect(onHit).not.toHaveBeenCalled();
    vi.advanceTimersByTime(LASER.drawMs);
    expect(onHit).toHaveBeenCalledOnce();
    expect(document.querySelector('.fx-splash')).toBeTruthy();
  });

  it('lands nothing when its target went while it drew', () => {
    vi.useFakeTimers();
    const onHit = vi.fn();
    const to = placed(200);
    laser(placed(0), to, { onHit });
    to.remove();
    vi.advanceTimersByTime(LASER.drawMs + LASER.splashMs);
    expect(onHit).not.toHaveBeenCalled();
    expect(document.querySelector('.fx-splash')).toBeNull();
    expect(document.querySelector('.fx-laser')).toBeNull();
  });
});
