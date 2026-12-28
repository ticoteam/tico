import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Select } from './Select';

const TEAMS = [
  { value: 'product', label: 'Product' },
  { value: 'engineering', label: 'Engineering' },
  { value: 'growth', label: 'Growth', disabled: true },
];

describe('Select', () => {
  it('shows the chosen value, opens and picks another', async () => {
    const onValueChange = vi.fn();
    render(<Select label="Team" options={TEAMS} value="engineering" onValueChange={onValueChange} />);
    const trigger = screen.getByRole('combobox', { name: /Team/ });
    expect(trigger.textContent).toBe('Engineering');
    fireEvent.click(trigger);
    const option = await screen.findByRole('option', { name: 'Product' });
    fireEvent.pointerDown(option, { pointerType: 'mouse' });
    fireEvent.click(option);
    expect(onValueChange).toHaveBeenCalledWith('product');
  });

  it('shows the placeholder, and closes with Escape', async () => {
    render(<Select label="Pipeline" options={TEAMS} value={null} placeholder="Pipeline" onValueChange={() => {}} />);
    const trigger = screen.getByRole('combobox', { name: /Pipeline/ });
    expect(trigger.querySelector('.ph')?.textContent).toBe('Pipeline');
    fireEvent.click(trigger);
    const list = await screen.findByRole('listbox');
    fireEvent.keyDown(list, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
  });

  it('filters choices without changing the selected value until an option is picked', async () => {
    const pick = vi.fn();
    render(<Select label="Team" options={TEAMS} value="engineering" onValueChange={pick} />);
    fireEvent.click(screen.getByRole('combobox', { name: /Team/ }));
    const search = await screen.findByPlaceholderText('Search');
    fireEvent.input(search, { target: { value: 'rodu' }, inputType: 'insertText' });
    await waitFor(() => expect(screen.queryByRole('option', { name: /Engineering/ })).toBeNull());
    expect(pick).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('option', { name: 'Product' }));
    expect(pick).toHaveBeenCalledWith('product');
  });

  it('does not open while disabled', () => {
    render(<Select label="Team" look="quiet" labelHidden options={TEAMS} value="product" disabled onValueChange={() => {}} />);
    fireEvent.click(screen.getByRole('combobox', { name: 'Team' }));
    expect(screen.queryByRole('listbox')).toBeNull();
  });
});

describe('Select on a phone', () => {
  afterEach(() => {
    delete document.documentElement.dataset.layout;
  });

  it('opens its list as a sheet over a scrim, and a tap on the scrim closes it', async () => {
    document.documentElement.dataset.layout = 'cards';
    render(<Select label="Team" options={TEAMS} value="engineering" onValueChange={() => {}} />);
    fireEvent.click(screen.getByRole('combobox', { name: /Team/ }));
    const list = await screen.findByRole('listbox');
    expect(list.closest('.menu.is-sheet')).not.toBeNull();
    expect(screen.getByRole('dialog', { name: 'Team' })).toBeTruthy();
    const scrim = document.querySelector<HTMLElement>('.scrim');
    expect(scrim).not.toBeNull();
    fireEvent.pointerDown(scrim!);
    fireEvent.mouseDown(scrim!);
    fireEvent.click(scrim!);
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
  });

  it("keeps its scrim hidden while closed, so a dialog's buttons stay pressable", async () => {
    document.documentElement.dataset.layout = 'cards';
    render(<Select label="Hand its work to" options={TEAMS} value="product" onValueChange={() => {}} />);
    fireEvent.focus(screen.getByRole('combobox', { name: /Hand its work to/ }));
    expect(document.querySelector('.kit-dim:not([hidden])')).toBeNull();
  });
});
