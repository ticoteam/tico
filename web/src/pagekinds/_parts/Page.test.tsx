import type { ReactNode } from 'react';
import { within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Button } from '@/kit/Button';
import { List } from '@/pagekinds/List';
import { ListAndItem } from '@/pagekinds/ListAndItem';
import type { StateProps } from '@/pagekinds/types';
import { TrailContext } from '@/shell';
import { showPage } from './test-page';

/* One filled button to a page: an empty page's action carries it in the empty state and the head's draws plain; a page
   with rows carries it in the head. */

afterEach(() => {
  vi.restoreAllMocks();
  delete document.documentElement.dataset.layout;
});

const add = (
  <Button variant="primary" onClick={() => {}}>
    Add watch
  </Button>
);

const fills = (main: HTMLElement) => Array.from(main.querySelectorAll('.btn-fill'));

function list(s: StateProps) {
  return <List title="Listening" path="/listening" actions={add} empty={{ title: 'No watches yet', action: add }} sections={<p>A watch</p>} {...s} />;
}

describe('the one filled button', () => {
  it('sits in the empty state on an empty page, and the head draws its action plain', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const main = await showPage(list({ state: 'empty' }));
    expect(fills(main)).toHaveLength(1);
    expect(fills(main)[0]!.closest('.empty')).not.toBeNull();
    const head = main.querySelector('header')!;
    expect(within(head).getByRole('button', { name: 'Add watch' }).className).toBe('btn');
    expect(warn).not.toHaveBeenCalled();
  });

  it('sits in the head on a page with rows', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const main = await showPage(list({ state: 'ready' }));
    expect(fills(main)).toHaveLength(1);
    expect(fills(main)[0]!.closest('header')).not.toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });

  it('is Try again on a page that did not load', async () => {
    const main = await showPage(list({ state: 'fault', onRetry: () => {} }));
    expect(fills(main).map((b) => b.textContent)).toEqual(['Try again']);
  });

  it('stays in the head of an empty page whose empty state has no action', async () => {
    const main = await showPage(<List title="Disputes" path="/disputes" actions={add} state="empty" empty={{ title: 'No disputes' }} sections={null} />);
    expect(fills(main)).toHaveLength(1);
    expect(fills(main)[0]!.closest('header')).not.toBeNull();
  });

  it('holds in the list-and-item kind too', async () => {
    const main = await showPage(
      <ListAndItem title="Threads" path="/threads" actions={add} state="empty" empty={{ title: 'No threads', action: add }} list={null} item={null} />,
    );
    expect(fills(main)).toHaveLength(1);
    expect(fills(main)[0]!.closest('.empty')).not.toBeNull();
  });
});

/* A head's search box: first of the controls on a wide screen; on a phone (whose head shows only the phone's controls)
   on its own line under the head. */
describe('the search slot', () => {
  const find = <input className="search" aria-label="Search watches" />;
  const page = () => <List title="Listening" path="/listening" search={find} actions={add} state="ready" sections={<p>A watch</p>} />;

  it('sits first in the head on a wide screen', async () => {
    const main = await showPage(page());
    const box = within(main).getByRole('textbox', { name: 'Search watches' });
    expect(box.closest('.pk-acts')?.firstElementChild).toBe(box);
    expect(main.querySelector('.pk-find')).toBeNull();
  });

  it('moves under the head on a phone', async () => {
    document.documentElement.dataset.layout = 'cards';
    const main = await showPage(page());
    const box = within(main).getByRole('textbox', { name: 'Search watches' });
    expect(box.closest('.pk-find')).not.toBeNull();
    expect(box.closest('header')).toBeNull();
    expect(within(main.querySelector('header')!).getByRole('button', { name: 'Add watch' })).toBeTruthy();
  });
});

/* A crumb head: "Parent › Current" on one line, the step above the way back, the page's name once. */
describe('the crumb head', () => {
  const trail = [{ label: 'Acme', to: '/' }, { label: 'Tasks', to: '/tasks' }, { label: 'Engineering' }];
  const page = (crumb: true | ReactNode = true) => (
    <TrailContext value={trail}>
      <List title="Engineering" path="/tasks/eng" crumb={crumb} state="ready" sections={<p>A task</p>} />
    </TrailContext>
  );

  it('is the step above and the page, the step above going back up, with no Back arrow on a phone', async () => {
    document.documentElement.dataset.layout = 'cards';
    const head = (await showPage(page(), '/tasks/eng')).querySelector('header')!;
    const crumb = within(head).getByRole('navigation', { name: 'Breadcrumb' });
    expect(within(crumb).getByRole('link', { name: 'Tasks' }).getAttribute('href')).toBe('/tasks');
    expect(within(crumb).getByRole('heading', { level: 1, name: 'Engineering' }).getAttribute('aria-current')).toBe('page');
    expect(within(head).getAllByText('Engineering')).toHaveLength(1);
    expect(within(head).queryByRole('link', { name: /^Back/ })).toBeNull();
  });

  it('takes a node for the current part, still once', async () => {
    const head = (await showPage(page(<button type="button">Engineering</button>), '/tasks/eng')).querySelector('header')!;
    expect(within(within(head).getByRole('heading', { level: 1 })).getByRole('button', { name: 'Engineering' })).toBeTruthy();
    expect(within(head).getAllByText('Engineering')).toHaveLength(1);
  });
});
