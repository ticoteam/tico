import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { dragTo } from '@/test/drag';
import { useDrag } from './Drag';

function Board({ rows, drop }: { rows: string[]; drop: (to: string | null, row: string | null) => void }) {
  const drag = useDrag({ zones: '[data-zone]', drop: (zone, row) => drop(zone.getAttribute('data-zone'), row.textContent) });
  return (
    <>
      {rows.map((r) => (
        <div key={r} ref={drag}>
          {r}
        </div>
      ))}
      <div data-zone="done">Done</div>
    </>
  );
}

it('a row a long list stops drawing while it is dragged still lands, and leaves nothing marked', () => {
  const drop = vi.fn();
  const { rerender } = render(<Board rows={['One', 'Two']} drop={drop} />);
  dragTo(screen.getByText('One'), screen.getByText('Done'), { during: () => rerender(<Board rows={['Two']} drop={drop} />) });
  expect(drop.mock.calls).toEqual([['done', 'One']]);
  expect(document.querySelector('[data-drop], .is-drag')).toBeNull();
  // the zones took drops only while it was dragged
  dragTo(screen.getByText('Two'), screen.getByText('Done'));
  expect(drop).toHaveBeenCalledTimes(2);
});
