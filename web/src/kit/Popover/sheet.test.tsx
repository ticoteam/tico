import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Dialog } from '@/kit/Dialog';
import { Menu, MenuItem } from '@/kit/Menu';
import { Select } from '@/kit/Select';

/** iOS's keyboard: the window keeps its height, the visual viewport loses the keys' and may be panned down. */
function phoneKeyboard() {
  const vv = Object.assign(new EventTarget(), { height: window.innerHeight, scale: 1, offsetTop: 0 });
  vi.stubGlobal('visualViewport', vv);
  return (height: number, pan = 0) => {
    Object.assign(vv, { height: window.innerHeight - height, offsetTop: pan });
    vv.dispatchEvent(new Event('resize'));
  };
}
const lift = (el: HTMLElement) => el.style.getPropertyValue('--kb');

describe('A sheet with a field, over the keyboard', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    delete document.documentElement.dataset.layout;
  });

  it('lifts a dialog by what the keyboard hides, less what iOS panned, and puts it down again', async () => {
    const keys = phoneKeyboard();
    render(<Dialog open onOpenChange={() => {}} title="Add a person"><input aria-label="Email" /></Dialog>);
    const dialog = await screen.findByRole('dialog');
    keys(336);
    await waitFor(() => expect(lift(dialog)).toBe('336px'));
    keys(336, 100);
    await waitFor(() => expect(lift(dialog)).toBe('236px'));
    // what was panned past is taken off its height, so its title is not over the top of what is seen
    expect(dialog.style.getPropertyValue('--vv-top')).toBe('100px');
    // the iPad's shortcut bar is no keyboard
    keys(55);
    await waitFor(() => expect(lift(dialog)).toBe('0px'));
  });

  it('brings the field typed in back into view as the keys come up, and not as a finger scrolls and iOS pans', async () => {
    const keys = phoneKeyboard();
    render(<Dialog open onOpenChange={() => {}} title="Add a person"><input aria-label="Email" /></Dialog>);
    const dialog = await screen.findByRole('dialog');
    const field = screen.getByLabelText('Email');
    dialog.getBoundingClientRect = () => new DOMRect(0, 0, 390, 300);
    field.getBoundingClientRect = () => new DOMRect(0, 600 - dialog.scrollTop, 390, 24);
    field.focus();
    keys(336);
    await waitFor(() => expect(dialog.scrollTop).toBe(462));
    dialog.scrollTop = 80;
    keys(336, 100);
    await waitFor(() => expect(lift(dialog)).toBe('236px'));
    expect(dialog.scrollTop).toBe(80);
  });

  it("lifts a menu's and a select's list, whose search is typed in", async () => {
    document.documentElement.dataset.layout = 'cards';
    const keys = phoneKeyboard();
    render(
      <>
        <Menu trigger={<button type="button">Pipeline</button>}>
          {['Dev', 'Legal', 'Support'].map((name) => <MenuItem key={name} label={name} on={false} onSelect={() => {}} />)}
        </Menu>
        <Select label="Stage" options={[{ value: 'todo', label: 'To do' }]} value="todo" onValueChange={() => {}} />
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Pipeline' }));
    const menu = (await screen.findByLabelText('Search menu')).closest<HTMLElement>('.is-sheet')!;
    keys(336);
    await waitFor(() => expect(lift(menu)).toBe('336px'));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Legal' }));
    await waitFor(() => expect(screen.queryByLabelText('Search menu')).toBeNull());
    fireEvent.click(screen.getByRole('combobox', { name: /Stage/ }));
    const list = (await screen.findByLabelText('Search Stage')).closest<HTMLElement>('.is-sheet')!;
    await waitFor(() => expect(lift(list)).toBe('336px'));
  });
});
