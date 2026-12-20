import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { InboxRewrite, InboxRewriteChoice } from './queries';
import { composeRules, parseRules, RulesSheet } from './RulesSheet';

/* The Inbox Rules sheet: a box each for Prioritize, Deprioritize and Hide, read from and saved as one text with those
   headings; older rules written under no heading are shown in their own box and saved back as they are, so nothing the
   person wrote is lost; Re-sort asks the page to sort by the rules as they are. Fictional words only. */
const { saveRules, toast } = vi.hoisted(() => ({ saveRules: vi.fn(), toast: vi.fn() }));
vi.mock('./queries', () => ({ saveRules }));
vi.mock('@/kit/Toast', () => ({ toast }));

const box = (name: string) => screen.getByRole('textbox', { name }) as HTMLTextAreaElement;

function sheet(rules: string, onResort?: () => void) {
  const onOpenChange = vi.fn();
  render(<RulesSheet open onOpenChange={onOpenChange} rules={rules} readSeq={1} onResort={onResort} />);
  return onOpenChange;
}

afterEach(() => {
  cleanup();
  saveRules.mockReset();
  toast.mockReset();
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

  it('keeps words that look like a heading in the box they were in when another box is edited and saved', () => {
    // The server stores the text trimmed (backend/inbox.py put_inbox_rules), so each save goes through that here.
    const saved = (sections: Parameters<typeof composeRules>[0]) => parseRules(composeRules(sections).trim());
    const stored = parseRules('Prioritize: Hide: customers');
    expect(stored).toEqual({ prioritize: 'Hide: customers', deprioritize: '', hide: '', other: '' });
    const edited = { ...stored, deprioritize: 'vendor FYIs' };
    expect(saved(edited)).toEqual(edited);
    expect(saved(saved(edited))).toEqual(edited);
    const typed = { prioritize: 'customers\nDeprioritize: investors', deprioritize: '', hide: 'newsletters', other: 'Keep it short.\nhide: receipts' };
    expect(saved(typed)).toEqual(typed);
    const older = 'Prioritize:\ncustomers\n  Hide: receipts';
    expect(composeRules({ ...parseRules(older), deprioritize: 'vendor FYIs' })).toBe(`${older}\n\nDeprioritize:\nvendor FYIs`);
  });

  it('keeps a first line that looks like a heading in the Other box through a save, which the server trims', () => {
    // The server stores the text trimmed (backend/inbox.py put_inbox_rules), so each save goes through that here.
    const saved = (sections: Parameters<typeof composeRules>[0]) => parseRules(composeRules(sections).trim());
    const typed = { prioritize: 'customers', deprioritize: '', hide: '', other: 'Hide: receipts\nKeep it short.' };
    expect(saved(typed)).toEqual(typed);
    expect(saved(saved(typed))).toEqual(typed);
    const alone = { prioritize: '', deprioritize: '', hide: '', other: 'hide: receipts' };
    expect(saved(alone)).toEqual(alone);
    // A real heading at the start is still a heading.
    expect(composeRules({ prioritize: 'customers', deprioritize: '', hide: '', other: '' })).toBe('Prioritize:\ncustomers');
  });

  it('takes no more room than the one-space escape did, so rules at the server length limit still save', () => {
    // The server refuses rules longer than 4,000 characters (backend/inbox.py RULES_MAX), counted before its trim.
    const full = { prioritize: '', deprioritize: '', hide: '', other: `Hide: ${'r'.repeat(3993)}` };
    expect(composeRules(full)).toHaveLength(4000);
    expect(parseRules(composeRules(full).trim())).toEqual(full);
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

  it('shows the reason a save was refused and keeps the edit', async () => {
    saveRules.mockRejectedValueOnce(new ApiError(422, 'validation', 'The inbox rule is too long.'));
    const onOpenChange = sheet('');
    fireEvent.change(box('Hide'), { target: { value: 'Newsletters.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith({ text: "Couldn't save your rules", name: 'The inbox rule is too long.', kind: 'failed' }));
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(box('Hide').value).toBe('Newsletters.');
  });

  it('shows no Other box without older words, and Re-sort closes the sheet and re-sorts without saving', () => {
    const onResort = vi.fn();
    const onOpenChange = sheet('Prioritize:\nCustomers.', onResort);
    expect(box('Prioritize').value).toBe('Customers.');
    expect(box('Deprioritize').value).toBe('');
    expect(screen.queryByRole('textbox', { name: 'Other (from your earlier rules)' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Revert rules' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Re-sort' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onResort).toHaveBeenCalledTimes(1);
    expect(saveRules).not.toHaveBeenCalled();
  });

  it('holds Re-sort while the boxes have unsaved edits', () => {
    sheet('Prioritize:\nCustomers.', vi.fn());
    fireEvent.change(box('Hide'), { target: { value: 'Newsletters.' } });
    expect(screen.getByRole('button', { name: 'Re-sort' }).hasAttribute('disabled')).toBe(true);
  });

  it('offers no Re-sort where the page has no order to sort', () => {
    sheet('Prioritize:\nCustomers.');
    expect(screen.queryByRole('button', { name: 'Re-sort' })).toBeNull();
  });

  it('notifies onSaved without forcing an immediate inbox reread when onSaved is provided', async () => {
    saveRules.mockImplementation(async (rules: string) => ({ rules, previous_rules: '', can_revert: true, after_read: 1 }));
    const onOpenChange = vi.fn();
    const onSaved = vi.fn();
    render(
      <RulesSheet
        open
        onOpenChange={onOpenChange}
        rules={'Hide:\nNewsletters'}
        readSeq={1}
        onSaved={onSaved}
      />,
    );
    fireEvent.change(box('Hide'), { target: { value: 'Newsletters\nCold sales' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saveRules).toHaveBeenCalledWith('Hide:\nNewsletters\nCold sales', { reread: false }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onSaved).toHaveBeenCalledWith();
  });
});

/* Which word on the rules the sheet shows: the saved rules when it opens (the page opens it through `open` and its read
   lands after the sheet mounts), and a save's answer until a read started after the save; what the person types stays.
   The rules here sit in the Hide box. */
describe('RulesSheet, the newest rules', () => {
  const hide = (words: string) => `Hide:\n${words}`;
  const SAVED = 'Focus on things that are from humans asking for things.';
  const OLDER = 'Newsletters.';

  /** As the Inbox page draws it: the rules of the newest page it holds, from read number `seq` (0 while loading). */
  const at = (open: boolean, rules: string, seq: number) => <RulesSheet open={open} onOpenChange={() => {}} rules={rules} readSeq={seq} />;
  const type = (words: string) => fireEvent.change(box('Hide'), { target: { value: words } });
  const press = async (name: string) => {
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name }));
    });
  };

  /** Opens on `rules` (read 1), saves SAVED over them; `startedBefore` reads had started when the save's answer came. */
  async function saveOver(rules: string, startedBefore = 1) {
    saveRules.mockResolvedValueOnce({ rules: hide(SAVED), previous_rules: rules, can_revert: true, after_read: startedBefore });
    const view = render(at(true, rules, 1));
    type(SAVED);
    await press('Save');
    return view;
  }

  it('shows the saved rules when opened after the Inbox has loaded them', () => {
    // The page mounts the sheet closed before its first read lands, so the rules start empty.
    const { rerender } = render(at(false, '', 0));
    rerender(at(false, hide(SAVED), 1));
    // The Inbox's own button opens it through the prop, not through the dialog's onOpenChange.
    rerender(at(true, hide(SAVED), 1));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('shows the saved rules when they arrive while the sheet is open and untouched', () => {
    const { rerender } = render(at(true, '', 0));
    rerender(at(true, hide(SAVED), 1));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('starts again from the saved rules when reopened after an unsaved edit', () => {
    const { rerender } = render(at(true, hide(SAVED), 1));
    type('half typed');
    rerender(at(false, hide(SAVED), 1));
    rerender(at(true, hide(SAVED), 1));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('keeps a draft typed while the sheet is open when the saved rules change underneath it', () => {
    const { rerender } = render(at(true, hide(SAVED), 1));
    type('my draft');
    rerender(at(true, hide('Rules saved from another device.'), 2));
    expect(box('Hide').value).toBe('my draft');
  });

  it('keeps what the person typed even after a read brings the same words and a later read changes them', () => {
    const { rerender } = render(at(true, hide(OLDER), 1));
    type(SAVED);
    rerender(at(true, hide(SAVED), 2));
    rerender(at(true, hide('Rules saved from another device.'), 3));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('after an unsaved edit and a reopen, rules that land while the boxes are untouched show again', () => {
    const { rerender } = render(at(true, hide(OLDER), 1));
    type('half typed');
    rerender(at(false, hide(OLDER), 1));
    rerender(at(true, hide(OLDER), 1));
    rerender(at(true, hide(SAVED), 2));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('fills the boxes when the rules arrive after the person typed and deleted while the Inbox was loading', () => {
    const { rerender } = render(at(true, '', 0));
    type('a');
    type('');
    rerender(at(true, hide(SAVED), 1));
    expect(box('Hide').value).toBe(SAVED);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
  });

  it('fills the boxes when the person deletes what they typed after the rules arrived under it', () => {
    const { rerender } = render(at(true, '', 0));
    type('a');
    rerender(at(true, hide(SAVED), 1));
    expect(box('Hide').value).toBe('a');
    type('');
    expect(box('Hide').value).toBe(SAVED);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
  });

  it('shows the rules just saved when reopened before the Inbox reads them again', async () => {
    // No rules yet, and the Inbox's read after the save has not landed: the page still passes the old answer.
    const { rerender } = await saveOver('');
    rerender(at(false, '', 1));
    rerender(at(true, '', 1));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('keeps the rules just saved when another view of the Inbox is still loading', async () => {
    const { rerender } = await saveOver(hide(OLDER));
    // switched to Snoozed: its first read has not landed, so the page has no rules to pass
    rerender(at(false, '', 0));
    rerender(at(true, '', 0));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('keeps the rules just saved over a view read before the save', async () => {
    const { rerender } = await saveOver(hide(OLDER));
    // a view cached before the save, with the rules it read then (older still)
    rerender(at(false, hide('Receipts.'), 1));
    rerender(at(true, hide('Receipts.'), 1));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('keeps the rules just saved over a Refresh that started before the save and landed after it', async () => {
    // Refresh (read 2) was sent before the save's answer came and lands after it, with the rules from before.
    const { rerender } = await saveOver('', 2);
    rerender(at(false, '', 2));
    rerender(at(true, '', 2));
    expect(box('Hide').value).toBe(SAVED);
  });

  it('takes a read started after the save over the save, even with the text read before it', async () => {
    const { rerender } = await saveOver(hide(OLDER));
    // another session put the older rules back
    rerender(at(false, hide(OLDER), 2));
    rerender(at(true, hide(OLDER), 2));
    expect(box('Hide').value).toBe(OLDER);
  });

  it('once a newer read has won, a loading or older view does not bring the save back', async () => {
    const { rerender } = await saveOver(hide(OLDER));
    rerender(at(false, hide('Third rules.'), 2));
    rerender(at(false, '', 0));
    rerender(at(true, '', 0));
    expect(box('Hide').value).toBe('Third rules.');
    rerender(at(false, hide(OLDER), 1));
    rerender(at(true, hide(OLDER), 1));
    expect(box('Hide').value).toBe('Third rules.');
  });
});

describe('RulesSheet, LLM rewrites setting', () => {
  const MODELS: InboxRewriteChoice[] = [{ id: 'tico-low-1.0', name: 'Haiku' }, { id: 'claude-sonnet-4-5', name: 'Sonnet' }];
  const POOLS: InboxRewriteChoice[] = [{ id: 'default', name: 'Default' }, { id: 'human:u1', name: 'Your pool' }];
  const OFF: InboxRewrite = { enabled: false, model: 'tico-low-1.0', pool: 'default' };
  const props = (more: Partial<Parameters<typeof RulesSheet>[0]> = {}) => ({
    open: true, onOpenChange: () => {}, rules: 'Hide:\nSpam', readSeq: 1, rewrite: OFF, rewriteModels: MODELS, rewritePools: POOLS, rewriteReadSeq: 1, ...more,
  });
  const pick = async (label: string, name: string) => {
    fireEvent.click(screen.getByRole('combobox', { name: new RegExp(label) }));
    const opt = await screen.findByRole('option', { name });
    fireEvent.pointerDown(opt, { pointerType: 'mouse' });
    fireEvent.click(opt);
  };
  const sw = () => screen.getByRole('switch', { name: /LLM rewrites/i });

  it('saves settings-only changes, holds Re-sort while dirty, and preserves stored rewrite prefs on text-only or off saves', async () => {
    saveRules.mockImplementation(async (rules: string, opts?: { rewrite?: InboxRewrite }) => ({
      rules, previous_rules: '', can_revert: true, after_read: 2, rewrite: opts?.rewrite,
    }));
    const onSaved = vi.fn();
    const { rerender } = render(<RulesSheet {...props({ onSaved, onResort: vi.fn() })} />);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(sw());
    expect(screen.getByRole('button', { name: 'Re-sort' }).hasAttribute('disabled')).toBe(true);
    await pick('Model', 'Sonnet');
    await pick('Pool', 'Your pool');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const savedOn = { enabled: true, model: 'claude-sonnet-4-5', pool: 'human:u1' };
    await waitFor(() => expect(saveRules).toHaveBeenCalledWith('Hide:\nSpam', { reread: false, rewrite: savedOn }));
    expect(onSaved).toHaveBeenCalledTimes(1);

    // Text-only edit omits rewrite; toggling off preserves stored model/pool.
    rerender(<RulesSheet {...props({ open: false, readSeq: 3, rewrite: savedOn, rewriteReadSeq: 3 })} />);
    rerender(<RulesSheet {...props({ readSeq: 3, rewrite: savedOn, rewriteReadSeq: 3 })} />);
    fireEvent.change(box('Hide'), { target: { value: 'Spam\nReceipts' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saveRules).toHaveBeenLastCalledWith('Hide:\nSpam\nReceipts'));

    rerender(<RulesSheet {...props({ open: false, readSeq: 4, rewrite: savedOn, rewriteReadSeq: 4 })} />);
    rerender(<RulesSheet {...props({ readSeq: 4, rewrite: savedOn, rewriteReadSeq: 4 })} />);
    fireEvent.click(sw());
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saveRules).toHaveBeenLastCalledWith('Hide:\nSpam', { rewrite: { ...savedOn, enabled: false } }));
  });

  it('protects dirty rewrite drafts and ignores stale rewrite reads until a read after the save arrives', async () => {
    saveRules.mockResolvedValueOnce({
      rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2,
      rewrite: { enabled: true, model: 'claude-sonnet-4-5', pool: 'default' },
    });
    const { rerender } = render(<RulesSheet {...props({ rewrite: undefined, rewriteReadSeq: 0, rewriteLoading: true })} />);
    expect(sw().getAttribute('aria-disabled')).toBe('true');

    rerender(<RulesSheet {...props({ readSeq: 2, rewriteReadSeq: 2 })} />);
    fireEvent.click(sw());
    await pick('Model', 'Sonnet');
    rerender(<RulesSheet {...props({ readSeq: 2, rewriteReadSeq: 2, rewriteModels: [...MODELS, { id: 'm3', name: 'M3' }] })} />);
    expect(sw().getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Sonnet');

    // Save at after_read=2 (order 2.5): stale rewriteReadSeq=2 on reopen is ignored; rewriteReadSeq=4 supersedes.
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    rerender(<RulesSheet {...props({ open: false, readSeq: 3, rewriteReadSeq: 2 })} />);
    rerender(<RulesSheet {...props({ readSeq: 3, rewriteReadSeq: 2 })} />);
    expect(sw().getAttribute('aria-checked')).toBe('true');

    rerender(<RulesSheet {...props({ open: false, readSeq: 4, rewriteReadSeq: 4 })} />);
    rerender(<RulesSheet {...props({ readSeq: 4, rewriteReadSeq: 4 })} />);
    expect(sw().getAttribute('aria-checked')).toBe('false');
  });
});
