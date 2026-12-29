import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const run = vi.fn(() => Promise.resolve({}));
vi.mock('@/actions', () => ({ run: (...a: unknown[]) => run(...(a as [])) }));

const { openFileLink } = await import('./fileLinkClick');

function link(href: string) {
  const seen: boolean[] = [];
  render(
    <a
      href={href}
      onClick={(e) => {
        openFileLink(e, href);
        seen.push(e.defaultPrevented);
      }}
    >
      go
    </a>,
  );
  return { a: screen.getAllByText('go').at(-1)!, seen };
}

afterEach(() => run.mockClear());

describe('openFileLink', () => {
  it.each(['/library/files?file=f_123', '/library/pages?file=f_123'])('opens %s over the page', (href) => {
    const { a, seen } = link(href);
    fireEvent.click(a);
    expect(run).toHaveBeenCalledWith('files.view', { file: 'f_123' }, { via: 'click' });
    expect(seen).toEqual([true]);
  });

  it('leaves modified and middle clicks, other pages and bare Files to the link', () => {
    const { a, seen } = link('/library/files?file=f_123');
    fireEvent.click(a, { metaKey: true });
    fireEvent.click(a, { ctrlKey: true });
    fireEvent.click(a, { shiftKey: true });
    fireEvent.click(a, { button: 1 });
    for (const href of ['/library/files', '/tasks/engineering']) fireEvent.click(link(href).a);
    expect(run).not.toHaveBeenCalled();
    expect(seen).toEqual([false, false, false, false]);
  });

  it('leaves clicks inside Library › Files alone so list rows navigate with ?file= and Back works', () => {
    window.history.pushState({}, '', '/library/files?kind=page');
    try {
      const { a, seen } = link('/library/files?kind=page&file=f_123');
      fireEvent.click(a);
      expect(run).not.toHaveBeenCalled();
      expect(seen).toEqual([false]);
    } finally {
      window.history.pushState({}, '', '/');
    }
  });
});
