import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BoardFit } from './BoardFit';

const COL = 234;

/** A board of `n` open columns laid out side by side, its scroll position kept as a browser keeps it. */
function Board({ n, shape }: { n: number; shape: string }) {
  return (
    <div className="board-wrap">
      <div className="board">
        <div className="board-in">
          {Array.from({ length: n }, (_, i) => (
            <div
              key={i}
              className="col"
              data-target={`stage:s${i}`}
              ref={(el) => {
                if (el) Object.defineProperty(el, 'offsetLeft', { configurable: true, get: () => i * COL });
              }}
            />
          ))}
          <BoardFit shape={shape} />
        </div>
      </div>
    </div>
  );
}

function scrollable(board: HTMLElement) {
  let x = 0;
  Object.defineProperty(board, 'scrollLeft', { configurable: true, get: () => x, set: (v: number) => (x = v) });
}

afterEach(cleanup);

describe('BoardFit', () => {
  it('keeps a board scrolled by hand on its column when a live update refits it', () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(500);
    try {
      const view = render(<Board n={6} shape="a" />);
      const board = view.container.querySelector('.board') as HTMLElement;
      scrollable(board);
      expect(screen.queryByRole('button', { name: 'Earlier stages' })).toBeNull();
      // a trackpad scroll leaves column 3 at the left edge
      board.scrollLeft = 3 * COL;
      act(() => {
        fireEvent.scroll(board);
        board.dispatchEvent(new Event('scrollend'));
      });
      expect(screen.getByRole('button', { name: 'Earlier stages' })).toBeTruthy();
      // a card arrives in some column: the board refits and stays where the hand left it
      view.rerender(<Board n={6} shape="b" />);
      expect(board.scrollLeft).toBe(3 * COL);
      expect(screen.getByRole('button', { name: 'Earlier stages' })).toBeTruthy();
    } finally {
      width.mockRestore();
    }
  });
});
