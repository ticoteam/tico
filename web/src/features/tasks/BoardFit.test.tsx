import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BoardFit } from './BoardFit';

const COL = 234;

/** A board of `n` open columns laid out side by side, its scroll position kept as a browser keeps it. */
function Board({ n, shape, folded = -1 }: { n: number; shape: string; folded?: number }) {
  return (
    <div className="board-wrap">
      <div className="board">
        <div className="board-in">
          {Array.from({ length: n }, (_, i) => (
            <div
              key={i}
              className={i === folded ? 'col is-fold' : 'col'}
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

  it('a live update before a scroll settles keeps it, and the arrows step from where the board is', () => {
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(500);
    try {
      const view = render(<Board n={6} shape="a" />);
      const board = view.container.querySelector('.board') as HTMLElement;
      scrollable(board);
      board.scrollLeft = 3 * COL;
      act(() => {
        fireEvent.scroll(board);
      });
      // the card arrives while the scroll is still moving: no scrollend yet
      view.rerender(<Board n={6} shape="b" />);
      expect(board.scrollLeft).toBe(3 * COL);
      // a page holds two columns: from column 3, Earlier steps back a page to 1, and Later steps on from there
      fireEvent.click(screen.getByRole('button', { name: 'Earlier stages' }));
      expect(board.scrollLeft).toBe(1 * COL);
      fireEvent.click(screen.getByRole('button', { name: 'Later stages' }));
      expect(board.scrollLeft).toBe(3 * COL);
      fireEvent.click(screen.getByRole('button', { name: 'Later stages' }));
      expect(board.scrollLeft).toBe(5 * COL);
      fireEvent.click(screen.getByRole('button', { name: 'Earlier stages' }));
      expect(board.scrollLeft).toBe(4 * COL);
    } finally {
      width.mockRestore();
    }
  });

  it('decides on arrows by the board without their gutter, so a refit with them shown keeps them', () => {
    const wide = (el: Element) => !!el.closest('.board-wrap.has-more');
    // the arrows' gutter widens the board's right margin from 12px to 48px
    const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return wide(this) ? 464 : 500;
    });
    const real = window.getComputedStyle.bind(window);
    const style = vi.spyOn(window, 'getComputedStyle').mockImplementation((el, pseudo) => {
      const margins = { marginLeft: '0px', marginRight: wide(el) ? '48px' : '12px' };
      return new Proxy(real(el, pseudo), { get: (css, k) => (k in margins ? margins[k as keyof typeof margins] : Reflect.get(css, k)) });
    });
    try {
      // two open columns and a folded strip need 508px: more than the 500px board holds, less than 464px plus a 48px
      // margin taken for the plain board
      const view = render(<Board n={3} shape="a" folded={2} />);
      const wrap = view.container.querySelector('.board-wrap') as HTMLElement;
      expect(wrap.classList.contains('has-more')).toBe(true);
      view.rerender(<Board n={3} shape="b" folded={2} />);
      expect(wrap.classList.contains('has-more')).toBe(true);
      view.rerender(<Board n={3} shape="c" folded={2} />);
      expect(wrap.classList.contains('has-more')).toBe(true);
    } finally {
      style.mockRestore();
      width.mockRestore();
    }
  });
});
