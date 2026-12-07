import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { InboxRuleSections } from '@/api/schema';
import { RulesSheet } from './RulesSheet';

/* The Inbox Rules sheet: a box each for Prioritize, Deprioritize and Hide; older rules written under no heading are
   shown in their own box and saved back as they are, so nothing the person wrote is lost; Revert puts the previous
   text back whole. Fictional words only. */
const sent = vi.hoisted(() => ({ sections: vi.fn(), revert: vi.fn() }));
vi.mock('./queries', () => ({ saveRuleSections: sent.sections, revertRules: sent.revert }));
vi.mock('@/kit/Toast', () => ({ toast: vi.fn() }));

const empty: InboxRuleSections = { prioritize: '', deprioritize: '', hide: '', other: '' };
const box = (name: string) => screen.getByRole('textbox', { name }) as HTMLTextAreaElement;

function sheet(sections: InboxRuleSections, previous: string | null = null) {
  const onOpenChange = vi.fn();
  render(<RulesSheet open onOpenChange={onOpenChange} sections={sections} previous={previous} canRevert={previous !== null} />);
  return onOpenChange;
}

afterEach(() => {
  cleanup();
  sent.sections.mockReset();
  sent.revert.mockReset();
});

describe('RulesSheet', () => {
  it('keeps older rules in their own box and saves them back with the sections', async () => {
    const legacy = 'Low priority: anything from vendors.';
    sent.sections.mockImplementation(async (s: InboxRuleSections) => ({ rule_sections: s }));
    const onOpenChange = sheet({ ...empty, other: legacy });
    expect(box('Other (from your earlier rules)').value).toBe(legacy);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    fireEvent.change(box('Hide'), { target: { value: 'Newsletters.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(sent.sections).toHaveBeenCalledWith({ prioritize: '', deprioritize: '', hide: 'Newsletters.', other: legacy });
  });

  it('shows no Other box without older words, and Revert puts the previous text back whole', async () => {
    sent.revert.mockResolvedValue({ rule_sections: { ...empty, other: 'Before.' } });
    sheet({ ...empty, prioritize: 'Customers.' }, 'Before.');
    expect(box('Prioritize').value).toBe('Customers.');
    expect(box('Deprioritize').value).toBe('');
    expect(screen.queryByRole('textbox', { name: 'Other (from your earlier rules)' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Revert rules' }));
    await waitFor(() => expect(sent.revert).toHaveBeenCalledWith('Before.'));
    expect(sent.sections).not.toHaveBeenCalled();
  });
});
