import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { Field } from '@/kit/Field';
import { Panel } from './Panel';

function Page({ field }: { field: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Add risk
      </button>
      {open && (
        <Panel label="New risk" head={<b>New risk</b>} onClose={() => setOpen(false)}>
          <Field label="Name" value="" onValueChange={() => {}} autoFocus={field} />
        </Panel>
      )}
    </>
  );
}

const openPanel = () => {
  const opener = screen.getByRole('button', { name: 'Add risk' });
  opener.focus();
  fireEvent.click(opener);
  return opener;
};

describe('Panel focus', () => {
  it('stays in the first field, and goes back to the opener on Escape', () => {
    render(<Page field />);
    const opener = openPanel();
    expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Name' }));
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(screen.queryByRole('complementary')).toBeNull();
    expect(document.activeElement).toBe(opener);
  });

  it('goes to the panel when no field asks for it', () => {
    render(<Page field={false} />);
    const opener = openPanel();
    expect(document.activeElement).toBe(screen.getByRole('complementary', { name: 'New risk' }));
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(document.activeElement).toBe(opener);
  });
});
