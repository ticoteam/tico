import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { expectHeadAndTabs, showPage, stateTests, TABS } from '@/pagekinds/_parts/test-page';
import { ItemHead, ListAndItem } from './ListAndItem';

describe('ListAndItem', () => {
  it('puts the head, search, tabs and rows in the list column, and the item in its own', async () => {
    const main = await showPage(
      <ListAndItem
        title="Threads"
        path="/threads"
        tabs={TABS}
        search={<input aria-label="Search threads" />}
        list={<a href="/threads/1" data-target="thread:1">Launch</a>}
        itemHead={<ItemHead title="Launch" target="thread:1" back={{ to: '/threads', label: 'Threads' }} />}
        item={<p>The thread</p>}
        foot={<textarea aria-label="Message" />}
        itemLabel="Thread"
        open
      />,
    );
    expectHeadAndTabs(main, 'Threads', '/threads');
    const list = within(main).getByRole('region', { name: 'Threads' });
    expect(within(list).getByRole('textbox', { name: 'Search threads' })).toBeTruthy();
    expect(within(list).getByRole('link', { name: 'Launch' }).getAttribute('data-target')).toBe('thread:1');
    const item = within(main).getByRole('region', { name: 'Thread' });
    expect(within(item).getByRole('heading', { level: 2, name: 'Launch' })).toBeTruthy();
    expect(within(item).getByRole('link', { name: 'Back to Threads' })).toBeTruthy();
    expect(within(item).getByText('The thread')).toBeTruthy();
    expect(within(item).getByRole('textbox', { name: 'Message' })).toBeTruthy();
  });

  it('keeps the search and the reading column while the list loads or is empty', async () => {
    for (const state of ['loading', 'empty'] as const) {
      const main = await showPage(
        <ListAndItem title="Threads" path="/threads" state={state} search={<input aria-label="Search threads" />} list={null} itemLabel="Thread" />,
      );
      expect(within(main).getByRole('textbox', { name: 'Search threads' })).toBeTruthy();
      expect(within(main).getByRole('region', { name: 'Thread' })).toBeTruthy();
      cleanup();
    }
  });

  stateTests('Threads', (s) => <ListAndItem title="Threads" path="/threads" list={null} {...s} />);

  it('resets rename state and never overwrites the next item title when switching items mid-rename', () => {
    const renameA = vi.fn();
    const renameB = vi.fn();
    function Harness() {
      const [id, setId] = useState<'a' | 'b'>('a');
      return (
        <>
          <button type="button" onClick={() => setId('b')}>
            Switch
          </button>
          <ItemHead title={id === 'a' ? 'Alpha' : 'Beta'} target={`thread:${id}`} onRename={id === 'a' ? renameA : renameB} renameLabel="Thread name" />
        </>
      );
    }
    render(<Harness />);
    fireEvent.click(screen.getByRole('heading', { level: 2, name: 'Alpha' }));
    const input = screen.getByRole('textbox', { name: 'Thread name' }) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'Alpha edited' } });
    // Switching directly to item B (without blurring first) must cancel editing, not carry Alpha's input onto Beta
    fireEvent.click(screen.getByRole('button', { name: 'Switch' }));
    expect(screen.queryByRole('textbox', { name: 'Thread name' })).toBeNull();
    expect(screen.getByRole('heading', { level: 2, name: 'Beta' })).toBeTruthy();
    expect(renameB).not.toHaveBeenCalled();
  });

  it('resets controlled renaming when switching items in ItemHead', () => {
    const renameB = vi.fn();
    function ControlledHarness() {
      const [id, setId] = useState<'a' | 'b'>('a');
      const [renaming, setRenaming] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setId('b')}>
            Switch
          </button>
          <ItemHead
            title={id === 'a' ? 'Alpha' : 'Beta'}
            target={`thread:${id}`}
            onRename={id === 'a' ? vi.fn() : renameB}
            renaming={renaming}
            onRenamingChange={setRenaming}
            renameLabel="Thread name"
          />
        </>
      );
    }
    render(<ControlledHarness />);
    expect(screen.getByRole('textbox', { name: 'Thread name' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Switch' }));
    expect(screen.queryByRole('textbox', { name: 'Thread name' })).toBeNull();
    expect(screen.getByRole('heading', { level: 2, name: 'Beta' })).toBeTruthy();
    expect(renameB).not.toHaveBeenCalled();
  });
});
