import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { composeRules, parseRules, RulesSheet } from './RulesSheet';

/* The Inbox Rules sheet: a box each for Prioritize, Deprioritize and Hide, read from and saved as one text with those
   headings; older rules written under no heading are shown in their own box and saved back as they are, so nothing the
   person wrote is lost; Revert puts the previous text back whole. Fictional words only. */
const saveRules = vi.hoisted(() => vi.fn());
vi.mock('./queries', () => ({ saveRules }));
vi.mock('@/kit/Toast', () => ({ toast: vi.fn() }));

const box = (name: string) => screen.getByRole('textbox', { name }) as HTMLTextAreaElement;

function sheet(rules: string, previous: string | null = null) {
  const onOpenChange = vi.fn();
  render(<RulesSheet open onOpenChange={onOpenChange} rules={rules} previous={previous} canRevert={previous !== null} />);
  return onOpenChange;
}

afterEach(() => {
  cleanup();
  saveRules.mockReset();
});

describe('parseRules / composeRules', () => {
  it('reads headings in any case, keeps text under none word for word, and writes back what it reads', () => {
    const legacy = 'Low priority: anything from vendors.\nShow my manager first.';
    expect(parseRules(legacy)).toEqual({ prioritize: '', deprioritize: '', hide: '', other: legacy });
    expect(composeRules(parseRules(legacy))).toBe(legacy);
    const written = 'Keep it short.\n\nPRIORITIZE: customers\ninvestors\nhide:\nNewsletters.\nDeprioritize:  vendor FYIs';
    expect(parseRules(written)).toEqual({ prioritize: 'customers\ninvestors', deprioritize: 'vendor FYIs', hide: 'Newsletters.', other: 'Keep it short.' });
    const composed = composeRules(parseRules(written));
    expect(composed).toBe('Keep it short.\n\nPrioritize:\ncustomers\ninvestors\n\nDeprioritize:\nvendor FYIs\n\nHide:\nNewsletters.');
    expect(parseRules(composed)).toEqual(parseRules(written));
  });
});

describe('RulesSheet', () => {
  it('keeps older rules in their own box and saves them back with the boxes as one text', async () => {
    const legacy = 'Low priority: anything from vendors.';
    saveRules.mockImplementation(async (rules: string) => ({ rules, previous_rules: legacy, can_revert: true }));
    const onOpenChange = sheet(legacy);
    expect(box('Other (from your earlier rules)').value).toBe(legacy);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    fireEvent.change(box('Hide'), { target: { value: 'Newsletters.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(saveRules).toHaveBeenCalledWith(`${legacy}\n\nHide:\nNewsletters.`);
  });

  it('shows no Other box without older words, and Revert puts the previous text back whole', async () => {
    saveRules.mockResolvedValue({ rules: 'Before.', previous_rules: null, can_revert: false });
    sheet('Prioritize:\nCustomers.', 'Before.');
    expect(box('Prioritize').value).toBe('Customers.');
    expect(box('Deprioritize').value).toBe('');
    expect(screen.queryByRole('textbox', { name: 'Other (from your earlier rules)' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Revert rules' }));
    await waitFor(() => expect(saveRules).toHaveBeenCalledWith('Before.'));
  });
});
