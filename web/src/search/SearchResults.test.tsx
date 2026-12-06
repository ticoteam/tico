import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadAllActions } from '@/actions';
import type { SearchHit } from './define';
import * as results from './results';
import type { Group } from './results';
import { SearchDialog } from './SearchDialog';
import { closeSearch, openSearch } from './state';

// every area's actions, as Search loads them on its first open: these cases are about the rows, not that load
beforeAll(async () => {
  await loadAllActions();
});

// What typed words show: one pill a kind (Tasks first), Tasks' bars while its hits come, open tasks before a divider and
// the done and closed ones, a task's number, tags and pipeline only where they tell rows apart or were searched for.
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('./results', async (importOriginal) => {
  const original = await importOriginal<typeof results>();
  return { ...original, gather: vi.fn(), remember: vi.fn() };
});

const gather = vi.mocked(results.gather);
const task = (n: number, title: string, more: Partial<SearchHit> = {}): SearchHit => ({
  key: `task:${n}`,
  title,
  name: `#${n}`,
  number: n,
  run: { id: 'shell.goTo', input: { to: `/t/${n}` } },
  ...more,
});
const people: Group = { name: 'People', hits: [{ key: 'bot:sentry', title: 'Sentry Bot', run: { id: 'shell.goTo', input: { to: '/team/sentry' } } }] };
const threads: Group = { name: 'Threads', hits: [{ key: 'thread:a', title: 'the sentry dsn is set', run: { id: 'shell.goTo', input: { to: '/threads/a' } } }] };

async function open(q: string) {
  render(<SearchDialog />);
  act(() => openSearch(q));
  return screen.findByRole('combobox', { name: 'Search' });
}
const titles = () => screen.getAllByRole('option').map((o) => o.textContent);

beforeEach(() => vi.stubGlobal('fetch', async () => new Response(null, { status: 500 })));
afterEach(() => {
  act(() => closeSearch());
  gather.mockReset();
  vi.unstubAllGlobals();
});

describe('Search results', () => {
  it('splits results by kind into pills, Tasks first and shown, instead of a header over each group', async () => {
    gather.mockResolvedValue([people, threads, { name: 'Tasks', hits: [task(1, 'Turn on web Sentry')] }]);
    await open('sentry');
    const kinds = await screen.findByRole('group', { name: 'Kinds' });
    expect(within(kinds).getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Tasks 1', 'Comments 1', 'Files', 'People 1']);
    expect(screen.getByRole('button', { name: 'Tasks 1' }).getAttribute('aria-pressed')).toBe('true');
    expect(document.querySelector('.pal-group')).toBeNull();
    expect(within(screen.getByRole('listbox', { name: 'Tasks' })).getAllByRole('option').map((o) => o.textContent)).toEqual(['Turn on web Sentry']);

    fireEvent.click(screen.getByRole('button', { name: 'Comments 1' }));
    expect(within(screen.getByRole('listbox', { name: 'Comments' })).getAllByRole('option').map((o) => o.textContent)).toEqual(['the sentry dsn is set']);
    // a kind with nothing found says so
    fireEvent.click(screen.getByRole('button', { name: 'Files' }));
    const files = within(screen.getByRole('listbox', { name: 'Files' }));
    expect(await files.findByText('Nothing for')).toBeTruthy();
    expect(files.queryAllByRole('option')).toEqual([]);
  });

  it('shows Tasks’ bars while its hits are on their way, not "Nothing for", then the first kind that found something', async () => {
    let respond!: (groups: Group[]) => void;
    gather.mockImplementation((_q, _from, _actions, _ctx, _signal, early) => {
      early?.([people]);
      return new Promise<Group[]>((resolve) => (respond = resolve));
    });
    await open('sentry');
    expect(await screen.findByRole('status', { name: 'Searching' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Tasks' }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.queryByText(/Nothing for/)).toBeNull();
    await act(async () => respond([people]));
    expect(screen.queryByRole('status', { name: 'Searching' })).toBeNull();
    expect(screen.getByRole('button', { name: 'People 1' }).getAttribute('aria-pressed')).toBe('true');
    expect(titles()).toEqual(['Sentry Bot']);
  });

  it('says "Nothing for" the words once every answer is in and none found anything', async () => {
    gather.mockResolvedValue([]);
    await open('zzz');
    expect(await screen.findByText(/Nothing for/)).toBeTruthy();
    expect(screen.queryByRole('status', { name: 'Searching' })).toBeNull();
  });

  it('lists open tasks first, then a divider, then done ones with a ✓ and closed ones, muted', async () => {
    const tasks: Group = {
      name: 'Tasks',
      hits: [
        task(1, 'Rotate the Sentry DSN', { ended: 'done' }),
        task(2, 'Web Sentry DSN for production'),
        task(3, 'Sign the sentry tool in', { ended: 'closed' }),
        task(4, 'Turn on web Sentry'),
      ],
    };
    gather.mockResolvedValue([tasks]);
    await open('sentry');
    await screen.findByRole('listbox', { name: 'Tasks' });
    expect(titles()).toEqual(['Web Sentry DSN for production', 'Turn on web Sentry', '✓ Rotate the Sentry DSN', 'Sign the sentry tool in']);
    const list = screen.getByRole('listbox', { name: 'Tasks' });
    const order = [...list.children].map((el) => (el.classList.contains('pal-rule') ? 'divider' : el.className));
    expect(order).toEqual(['sr', 'sr', 'divider', 'sr is-done', 'sr is-closed']);
  });

  it('drops leading tags and the number unless searched for, and names the pipeline only for rows that share a title', async () => {
    const tasks: Group = {
      name: 'Tasks',
      hits: [
        task(38415, '(B) Plan the weekday review', { aside: 'General' }),
        task(2, 'Plan the weekday review', { aside: 'Growth' }),
        task(3, '(B) Plan the release', { aside: 'Dev' }),
      ],
    };
    gather.mockResolvedValue([tasks]);
    const field = await open('plan');
    await screen.findByRole('listbox', { name: 'Tasks' });
    expect(titles()).toEqual(['Plan the weekday review General', 'Plan the weekday review Growth', 'Plan the release']);

    fireEvent.change(field, { target: { value: '#38415' } });
    await screen.findByText('#38415', { exact: false });
    expect(titles()[0]).toBe('#38415 Plan the weekday review General');
    expect(titles()[2]).toBe('Plan the release');
  });
});
