import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { stateTests } from '@/pagekinds/_parts/test-page';
import { ItemHead, ListAndItem } from './ListAndItem';

describe('ListAndItem', () => {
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
