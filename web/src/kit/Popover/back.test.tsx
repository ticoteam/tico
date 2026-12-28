import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Dialog } from '@/kit/Dialog';
import { Menu, MenuItem, MenuSub } from '@/kit/Menu';
import { Select } from '@/kit/Select';
import { fakeBack } from '@/test/fakeBack';

const item = (name: string) => <MenuItem label={name} onSelect={() => {}} />;
const button = (name: string) => screen.findByRole('button', { name });

function Asks({ stays = false }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Add</button>
      <Dialog open={open} onOpenChange={(next) => !stays && setOpen(next)} title="Add a task" actions={<button type="button" onClick={() => setOpen(false)}>Cancel</button>}>
        <Select label="Stage" options={[{ value: 'todo', label: 'To do' }]} value="todo" onValueChange={() => {}} />
      </Dialog>
    </>
  );
}

describe('Back on an Android phone', () => {
  let back: () => boolean;
  let steps = 0;
  beforeEach(() => {
    document.documentElement.dataset.layout = 'cards';
    back = fakeBack();
    steps = history.length;
  });
  afterEach(() => {
    expect(history.length).toBe(steps);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    delete document.documentElement.dataset.layout;
  });

  it('closes a menu, its second level first, then leaves the page', async () => {
    render(<Menu trigger={<button type="button">More</button>}>{item('Copy')}<MenuSub label="Move to" searchable={false}>{item('Doing')}</MenuSub></Menu>);
    fireEvent.click(await button('More'));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Move to' }));
    await screen.findByRole('menuitem', { name: 'Doing' });
    expect(back()).toBe(true);
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: 'Doing' })).toBeNull());
    expect(screen.getByRole('menuitem', { name: 'Copy' })).toBeTruthy();
    expect(back()).toBe(true);
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: 'Copy' })).toBeNull());
    expect(back()).toBe(false);
  });

  it('closes the list open in a dialog, then the dialog', async () => {
    render(<Asks />);
    fireEvent.click(await button('Add'));
    fireEvent.click(await screen.findByRole('combobox', { name: /Stage/ }));
    await screen.findByLabelText('Search Stage');
    back();
    await waitFor(() => expect(screen.queryByRole('option')).toBeNull());
    expect(screen.getByRole('dialog', { name: 'Add a task' })).toBeTruthy();
    back();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(back()).toBe(false);
  });

  it('is the page’s own again once a dialog closed by a tap', async () => {
    render(<Asks />);
    fireEvent.click(await button('Add'));
    fireEvent.click(await button('Cancel'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(back()).toBe(false);
  });

  it('stays with a dialog that cannot close yet', async () => {
    render(<Asks stays />);
    fireEvent.click(await button('Add'));
    await screen.findByRole('dialog');
    expect(back()).toBe(true);
    await new Promise((r) => setTimeout(r));
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(back()).toBe(true);
  });

  it('is left to the browser on a computer, where the same watcher would also hear Escape', async () => {
    vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Macintosh) Chrome/143');
    render(<Asks />);
    fireEvent.click(await button('Add'));
    await screen.findByRole('dialog');
    expect(back()).toBe(false);
  });
});
