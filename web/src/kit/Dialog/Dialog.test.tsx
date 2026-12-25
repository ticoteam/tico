import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Button, FillContext } from '@/kit/Button';
import { Field, Search } from '@/kit/Field';
import { hasOpenModal } from '@/lib';
import { Dialog } from './Dialog';

function Harness({ onDelete = () => {} }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Delete
      </button>
      <Dialog
        open={open}
        onOpenChange={setOpen}
        alert
        title="Delete this task?"
        description="Its chat goes with it."
        actions={
          <>
            <Button onClick={() => setOpen(false)}>Cancel</Button>
            <Button variant="primary" onClick={() => { onDelete(); setOpen(false); }}>Delete task</Button>
          </>
        }
      />
    </>
  );
}

describe('Dialog', () => {
  it('is a sheet of its own: opened from a head that draws plain, its act stays filled', async () => {
    render(
      <FillContext value={false}>
        <Button variant="primary">Add watch</Button>
        <Dialog open onOpenChange={() => {}} title="Add a watch" actions={<Button variant="primary">Save</Button>} />
      </FillContext>,
    );
    expect((await screen.findByRole('button', { name: 'Save' })).className).toBe('btn btn-fill');
    expect(screen.getByRole('button', { name: 'Add watch', hidden: true }).className).toBe('btn');
  });

  it('opens named by its title, keeps focus inside, and acts', async () => {
    const onDelete = vi.fn();
    render(<Harness onDelete={onDelete} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Delete this task?' });
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
    fireEvent.click(screen.getByRole('button', { name: 'Delete task' }));
    expect(onDelete).toHaveBeenCalledOnce();
  });

  it('closes with Escape and gives focus back', async () => {
    render(<Harness />);
    const opener = screen.getByRole('button', { name: 'Delete' });
    opener.focus();
    fireEvent.click(opener);
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(opener));
  });

  it('starts with its title and ends with its buttons, the two the CSS holds in place while a tall dialog scrolls', async () => {
    render(<Dialog open onOpenChange={() => {}} title="Add webhook" actions={<Button variant="primary">Add</Button>}><p>fields</p></Dialog>);
    const dialog = await screen.findByRole('dialog', { name: 'Add webhook' });
    expect(dialog.firstElementChild?.tagName).toBe('H2');
    expect(dialog.lastElementChild?.className).toBe('modal-row');
  });

  describe('with a field', () => {
    function Named({ onSave = () => {} }: { onSave?: () => void }) {
      const [open, setOpen] = useState(false);
      const [name, setName] = useState('');
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>
            Rename
          </button>
          {open && (
            <Dialog open onOpenChange={setOpen} title="Rename Acme" actions={<Button variant="primary" disabled={!name} onClick={onSave}>Save</Button>}>
              <Field label="Name" value={name} onValueChange={setName} autoFocus />
              <Field label="Notes" area />
              <Search label="Find" value="" onValueChange={() => {}} />
            </Dialog>
          )}
        </>
      );
    }
    const outside = () => {
      const page = document.querySelector('.kit-viewport')!;
      fireEvent.pointerDown(page, { pointerType: 'mouse' });
      fireEvent.mouseDown(page);
      fireEvent.click(page);
    };
    const openIt = async () => {
      const opener = screen.getByRole('button', { name: 'Rename' });
      opener.focus();
      fireEvent.click(opener);
      const name = await screen.findByLabelText('Name');
      await waitFor(() => expect(document.activeElement).toBe(name));
      return { opener, name };
    };

    it('presses its filled button on Enter in a one-line field, once it can be pressed', async () => {
      const onSave = vi.fn();
      render(<Named onSave={onSave} />);
      const { name } = await openIt();
      fireEvent.keyDown(name, { key: 'Enter' });
      expect(onSave).not.toHaveBeenCalled();
      fireEvent.input(name, { target: { value: 'Acme' } });
      fireEvent.keyDown(name, { key: 'Enter', isComposing: true });
      fireEvent.keyDown(name, { key: 'Enter', repeat: true });
      fireEvent.keyDown(screen.getByLabelText('Notes'), { key: 'Enter' });
      fireEvent.keyDown(screen.getByLabelText('Find'), { key: 'Enter' });
      expect(onSave).not.toHaveBeenCalled();
      fireEvent.keyDown(name, { key: 'Enter' });
      expect(onSave).toHaveBeenCalledOnce();
    });

    it('closes on a press outside until something is typed, and on Escape always', async () => {
      render(<Named />);
      await openIt();
      outside();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      const { name } = await openIt();
      fireEvent.input(name, { target: { value: 'Acme' } });
      outside();
      expect(screen.getByLabelText('Name')).toBe(name);
      fireEvent.keyDown(name, { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    });

    it('gives focus back to its opener though the field took it first', async () => {
      render(<Named />);
      const { opener, name } = await openIt();
      fireEvent.keyDown(name, { key: 'Escape' });
      await waitFor(() => expect(document.activeElement).toBe(opener));
    });
  });

  it('gives focus back to its own opener, not to the one of a layer opened before it', async () => {
    function Two() {
      const [open, setOpen] = useState('');
      return (
        <>
          <button type="button" onClick={() => setOpen('a')}>Account</button>
          <button type="button" onClick={() => setOpen('b')}>New task</button>
          <Dialog open={open === 'a'} onOpenChange={() => setOpen('')} title="Account" actions={<Button>Sign out</Button>} />
          <Dialog open={open === 'b'} onOpenChange={() => setOpen('')} title="New task">
            <Field label="Title" autoFocus />
          </Dialog>
        </>
      );
    }
    render(<Two />);
    for (const name of ['Account', 'New task']) {
      const opener = screen.getByRole('button', { name });
      opener.focus();
      fireEvent.click(opener);
      const dialog = await screen.findByRole('dialog', { name });
      await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
      fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      await waitFor(() => expect(document.activeElement).toBe(opener));
    }
  });

  describe('on its way out', () => {
    let gone = () => {};
    const slowly = () => {
      const finished = new Promise<void>((done) => (gone = done));
      Element.prototype.getAnimations = () => [{ finished } as unknown as Animation];
    };
    afterEach(() => {
      gone();
      Reflect.deleteProperty(Element.prototype, 'getAnimations');
    });

    it('keeps what it said, and takes along a dialog opened from it', async () => {
      const Rename = ({ name, sure = false }: { name?: string; sure?: boolean }) => (
        <Dialog open={Boolean(name)} onOpenChange={() => {}} title={`Rename ${name}`}>
          {name && <p>It is {name} now.</p>}
          <Dialog open={sure} onOpenChange={() => {}} alert title="Discard it?" />
        </Dialog>
      );
      const { rerender } = render(<Rename name="Acme" sure />);
      await screen.findByRole('alertdialog', { name: 'Discard it?' });
      slowly();
      rerender(<Rename />);
      expect(screen.getByText('Rename Acme')).toBeTruthy();
      expect(screen.getByText('It is Acme now.')).toBeTruthy();
      expect(document.querySelectorAll('.kit-modal[data-open]')).toHaveLength(0);
      gone();
      await waitFor(() => expect(document.querySelector('.kit-modal')).toBeNull());
    });

    it('leaves the same way when its page stops drawing it: a picture nothing can reach', async () => {
      const { rerender } = render(<Dialog open onOpenChange={() => {}} title="Rename Acme" />);
      await screen.findByRole('dialog', { name: 'Rename Acme' });
      slowly();
      rerender(<i />);
      await waitFor(() => expect(document.querySelector('.dialog-stack[aria-hidden] .kit-modal[data-ending-style]')?.textContent).toBe('Rename Acme'));
      expect(screen.queryByRole('dialog')).toBeNull();
      gone();
      await waitFor(() => expect(document.querySelector('.kit-modal')).toBeNull());
    });

    it('is gone after it fades though a button in it was still busy, and never counts as an open dialog', async () => {
      const { rerender } = render(<Dialog open onOpenChange={() => {}} title="New task" actions={<Button busy>Add</Button>} />);
      await screen.findByRole('dialog', { name: 'New task' });
      slowly();
      const fade = Element.prototype.getAnimations;
      const breathing = { finished: new Promise(() => {}), effect: { getComputedTiming: () => ({ endTime: Infinity }) } } as unknown as Animation;
      Element.prototype.getAnimations = () => [...fade(), breathing];
      rerender(<i />);
      await waitFor(() => expect(document.querySelector('.kit-modal[data-ending-style]')).toBeTruthy());
      expect(hasOpenModal()).toBe(false);
      gone();
      await waitFor(() => expect(document.querySelector('.kit-modal')).toBeNull());
    });
  });
});
