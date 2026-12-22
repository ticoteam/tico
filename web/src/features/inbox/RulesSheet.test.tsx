import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { InboxRewriteChoice, InboxRewriteConfig, InboxRewriteModelChoice } from './queries';
import { CLAUDE_PLAN_POOL_ID, composeRules, parseRules, PERSONAL_PLAN_NOTE, RulesSheet } from './RulesSheet';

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

describe('RulesSheet, Summaries setting', () => {
  const MODELS: InboxRewriteModelChoice[] = [{ id: 'tico-low-1.0', name: 'Haiku' }, { id: 'claude-sonnet-4-5', name: 'Sonnet' }];
  const POOLS: InboxRewriteChoice[] = [
    { id: 'default', name: 'Tico AI Gateway' },
    { id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" },
    { id: 'human:u1', name: 'Your API keys' },
  ];
  const OFF: InboxRewriteConfig = { enabled: false, model: 'tico-low-1.0', pool: 'default' };
  const props = (more: Partial<Parameters<typeof RulesSheet>[0]> = {}) => ({
    open: true, onOpenChange: () => {}, rules: 'Hide:\nSpam', readSeq: 1, rewrite: OFF, rewriteModels: MODELS, rewritePools: POOLS, rewriteReadSeq: 1, ...more,
  });
  const pick = async (label: string, name: string) => {
    fireEvent.click(screen.getByRole('combobox', { name: new RegExp(label) }));
    const opt = await screen.findByRole('option', { name });
    fireEvent.pointerDown(opt, { pointerType: 'mouse' });
    fireEvent.click(opt);
  };
  const planModelButton = () => screen.getByRole('button', { name: 'Model' });
  const summaries = () => screen.getByRole('combobox', { name: /Summaries/ });
  const setMode = (name: 'Summarize all' | 'Summarize unclear items' | 'Off') => pick('Summaries', name);
  const saveHeld = () => screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled');

  const reopen = (rerender: (ui: React.ReactElement) => void, more: Partial<Parameters<typeof RulesSheet>[0]>) => {
    rerender(<RulesSheet {...props({ ...more, open: false })} />);
    rerender(<RulesSheet {...props(more)} />);
  };

  it('saves settings-only changes without sending rules text, holds Re-sort while dirty, and preserves stored rewrite prefs on text-only or off saves', async () => {
    saveRules.mockImplementation(async (rules: string | undefined, opts?: { rewrite?: InboxRewriteConfig }) => ({
      rules: rules ?? 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2, rewrite: opts?.rewrite,
    }));
    const onSaved = vi.fn();
    const { rerender } = render(<RulesSheet {...props({ onSaved, onResort: vi.fn() })} />);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    await setMode('Summarize unclear items');
    expect(screen.getByRole('button', { name: 'Re-sort' }).hasAttribute('disabled')).toBe(true);
    await pick('Pool', 'Your API keys');
    await pick('Model', 'Sonnet');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const savedOn = { enabled: true, model: 'claude-sonnet-4-5', pool: 'human:u1' };
    await waitFor(() => expect(saveRules).toHaveBeenCalledWith(undefined, { rewrite: savedOn, expected_rewrite: OFF }));
    expect(onSaved).not.toHaveBeenCalled();

    // Text-only edit with onSaved skips reread and notifies onSaved; toggling off keeps default invalidation.
    reopen(rerender, { readSeq: 3, rewrite: savedOn, rewriteReadSeq: 3, onSaved });
    fireEvent.change(box('Hide'), { target: { value: 'Spam\nReceipts' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saveRules).toHaveBeenLastCalledWith('Hide:\nSpam\nReceipts', { reread: false }));
    expect(onSaved).toHaveBeenCalledTimes(1);

    reopen(rerender, { readSeq: 4, rewrite: savedOn, rewriteReadSeq: 4, onSaved });
    await setMode('Off');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenLastCalledWith(undefined, {
        rewrite: { ...savedOn, enabled: false, summarize_all: false },
        expected_rewrite: savedOn,
      }),
    );
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  it('presents Pool first, opens compact grouped Harness/Model picker for personal pool, switches payer and runtime, preserves Haiku default, and saves historical claude-plan id', async () => {
    // Intentionally supply runtimes out of order to verify Claude / Codex / Antigravity ordering.
    const models: InboxRewriteModelChoice[] = [
      { id: 'gemini-3-flash', name: 'Gemini 3 Flash', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'antigravity' },
      { id: 'gpt-5-4', name: 'GPT 5.4', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'codex' },
      { id: 'claude-haiku-5-5', name: 'Claude Haiku 5.5', pools: [CLAUDE_PLAN_POOL_ID, 'default'], runtime: 'claude' },
      { id: 'claude-sonnet-5-5', name: 'Claude Sonnet 5.5', pools: [CLAUDE_PLAN_POOL_ID, 'default'], runtime: 'claude' },
      { id: 'gpt-5-mini', name: 'GPT-5 mini', pools: ['default', 'human:u1'] },
    ];
    saveRules.mockResolvedValueOnce({
      rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2,
      rewrite: { enabled: true, model: 'gpt-5-4', pool: CLAUDE_PLAN_POOL_ID },
    });
    render(
      <RulesSheet
        {...props({
          rewrite: { enabled: true, model: 'gpt-5-mini', pool: 'default' },
          rewriteModels: models,
          rewritePools: POOLS,
        })}
      />,
    );

    // Gateway keeps existing Pool + Model selects; personal pool note is hidden.
    const combos = screen.getAllByRole('combobox');
    expect(combos.map((el) => el.textContent)).toEqual(['Summarize unclear items', 'Tico AI Gateway', 'GPT-5 mini']);
    expect(screen.queryByText(PERSONAL_PLAN_NOTE)).toBeNull();

    // Selecting named personal pool picks first compatible Claude model (Haiku) and keeps picker collapsed until clicked.
    await pick('Pool', "Ada's pool");
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');
    expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull();
    expect(screen.getByText(PERSONAL_PLAN_NOTE)).toBeTruthy();

    // Clicking Model opens the compact picker with connected harnesses ordered Claude / Codex / Antigravity and no Effort control.
    fireEvent.click(planModelButton());
    const harnessGroup = await screen.findByRole('group', { name: 'Harness' });
    const harnessButtons = Array.from(harnessGroup.querySelectorAll('button'));
    expect(harnessButtons.map((b) => b.textContent)).toEqual(['Claude', 'Codex', 'Antigravity']);
    expect(screen.queryByText('Effort')).toBeNull();
    expect(screen.getByRole('radio', { name: 'Claude Haiku 5.5' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByRole('radio', { name: 'GPT-5 mini' })).toBeNull();

    // Switching Harness to Antigravity then dismissing via Escape does not mutate the selected model.
    fireEvent.click(screen.getByRole('button', { name: 'Antigravity' }));
    expect(screen.getByRole('radio', { name: 'Gemini 3 Flash' })).toBeTruthy();
    fireEvent.keyDown(screen.getByRole('dialog', { name: 'Choose model' }), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull());
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');

    // Picking a Codex model selects it immediately and closes the picker with no extra Apply tap.
    fireEvent.click(planModelButton());
    fireEvent.click(await screen.findByRole('button', { name: 'Codex' }));
    fireEvent.click(screen.getByRole('radio', { name: 'GPT 5.4' }));
    await waitFor(() => expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull());
    expect(planModelButton().textContent).toBe('GPT 5.4');

    // Reopening the picker lands on Codex with GPT 5.4 checked.
    fireEvent.click(planModelButton());
    expect((await screen.findByRole('radio', { name: 'GPT 5.4' })).getAttribute('aria-checked')).toBe('true');
    fireEvent.click(screen.getByRole('radio', { name: 'GPT 5.4' }));
    await waitFor(() => expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull());

    // Switching away to Gateway and API keys still uses standard selects; returning to personal pool restores Haiku default.
    await pick('Pool', 'Tico AI Gateway');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Claude Haiku 5.5');
    expect(screen.queryByText(PERSONAL_PLAN_NOTE)).toBeNull();
    await pick('Pool', 'Your API keys');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('GPT-5 mini');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');

    // Switch back to Codex GPT 5.4 and save: sends historical `claude-plan` pool id + actual catalog model id.
    fireEvent.click(planModelButton());
    fireEvent.click(await screen.findByRole('button', { name: 'Codex' }));
    fireEvent.click(screen.getByRole('radio', { name: 'GPT 5.4' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenCalledWith(undefined, {
        rewrite: { enabled: true, model: 'gpt-5-4', pool: CLAUDE_PLAN_POOL_ID },
        expected_rewrite: { enabled: true, model: 'gpt-5-mini', pool: 'default' },
      }),
    );
  });

  it('defaults new personal-pool selections to Sonnet 5.6 on Claude without changing Gateway, API keys, saved Haiku, or UI order', async () => {
    const sharedModels: InboxRewriteModelChoice[] = [
      { id: 'tico-low-1.0', name: 'Haiku (Gateway)', pools: ['default'] },
      { id: 'claude-haiku-5-5', name: 'Claude Haiku 5.5', pools: [CLAUDE_PLAN_POOL_ID, 'human:u1'], runtime: 'claude' },
      { id: 'claude-sonnet-5-6', name: 'Claude Sonnet 5.6', pools: [CLAUDE_PLAN_POOL_ID, 'human:u1'], runtime: 'claude' },
      { id: 'gpt-5-4', name: 'GPT 5.4', pools: [CLAUDE_PLAN_POOL_ID, 'human:u1'], runtime: 'codex' },
      { id: 'gemini-3-flash', name: 'Gemini 3 Flash', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'antigravity' },
    ];
    const planFirstPools: InboxRewriteChoice[] = [
      { id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" },
      { id: 'human:u1', name: 'Your API keys' },
    ];
    const apiFirstPools: InboxRewriteChoice[] = [
      { id: 'human:u1', name: 'Your API keys' },
      { id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" },
    ];
    const emptyOff: InboxRewriteConfig = { enabled: false, model: '', pool: '' };

    // No default opt-in; enabling a new personal-pool choice selects Sonnet 5.6 while keeping Haiku first in the picker list.
    const { rerender } = render(
      <RulesSheet {...props({ rewrite: emptyOff, rewriteModels: sharedModels, rewritePools: planFirstPools })} />,
    );
    expect(summaries().textContent).toBe('Off');
    await setMode('Summarize unclear items');
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Sonnet 5.6');
    fireEvent.click(planModelButton());
    const radios = await screen.findAllByRole('radio');
    expect(radios.map((r) => r.closest('label')?.textContent)).toEqual(['Claude Haiku 5.5', 'Claude Sonnet 5.6']);
    expect(screen.getByRole('radio', { name: 'Claude Sonnet 5.6' }).getAttribute('aria-checked')).toBe('true');
    fireEvent.click(screen.getByRole('radio', { name: 'Claude Sonnet 5.6' }));
    await waitFor(() => expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull());

    // Switching from Gateway picks Sonnet 5.6 for personal pool, while paid API keys stay on Haiku 5.5 even with shared models.
    saveRules.mockResolvedValueOnce({
      rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2,
      rewrite: { enabled: true, model: 'claude-sonnet-5-6', pool: CLAUDE_PLAN_POOL_ID },
    });
    const onGateway: InboxRewriteConfig = { enabled: true, model: 'tico-low-1.0', pool: 'default' };
    reopen(rerender, { readSeq: 2, rewriteReadSeq: 2, rewrite: onGateway, rewriteModels: sharedModels, rewritePools: POOLS });
    await pick('Pool', 'Your API keys');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Claude Haiku 5.5');
    await pick('Pool', 'Tico AI Gateway');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Haiku (Gateway)');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Sonnet 5.6');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenCalledWith(undefined, {
        rewrite: { enabled: true, model: 'claude-sonnet-5-6', pool: CLAUDE_PLAN_POOL_ID },
        expected_rewrite: onGateway,
      }),
    );

    // New opt-in with API keys first keeps provider ordering + Haiku 5.5, upgrades direct move to personal pool to Sonnet 5.6, and keeps explicit Codex choices.
    reopen(rerender, { readSeq: 3, rewriteReadSeq: 3, rewrite: emptyOff, rewriteModels: sharedModels, rewritePools: apiFirstPools });
    await setMode('Summarize unclear items');
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Your API keys');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Claude Haiku 5.5');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Sonnet 5.6');
    await pick('Pool', 'Your API keys');
    await pick('Model', 'GPT 5.4');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('GPT 5.4');

    // Saved Haiku on personal pool (enabled, on return from another pool, or re-enabled) remains as-is.
    const savedHaiku: InboxRewriteConfig = { enabled: true, model: 'claude-haiku-5-5', pool: CLAUDE_PLAN_POOL_ID };
    reopen(rerender, { readSeq: 4, rewriteReadSeq: 4, rewrite: savedHaiku, rewriteModels: sharedModels, rewritePools: POOLS });
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    await pick('Pool', 'Your API keys');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Claude Haiku 5.5');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');
    await pick('Pool', 'Tico AI Gateway');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Haiku (Gateway)');
    await pick('Pool', "Ada's pool");
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');
    reopen(rerender, {
      readSeq: 5,
      rewriteReadSeq: 5,
      rewrite: { ...savedHaiku, enabled: false },
      rewriteModels: sharedModels,
      rewritePools: POOLS,
    });
    await setMode('Summarize unclear items');
    expect(planModelButton().textContent).toBe('Claude Haiku 5.5');

    // Without Claude runtime, personal-pool default keeps existing Codex-before-Antigravity runtime order.
    const nonClaude = sharedModels.filter((m) => m.runtime === 'antigravity' || m.runtime === 'codex').reverse();
    reopen(rerender, { readSeq: 6, rewriteReadSeq: 6, rewrite: emptyOff, rewriteModels: nonClaude, rewritePools: planFirstPools });
    await setMode('Summarize unclear items');
    expect(planModelButton().textContent).toBe('GPT 5.4');
  });

  it('shows only connected harnesses, treats missing runtime metadata as Claude-only, and falls back to Personal pool when server omits name', async () => {
    const partialModels: InboxRewriteModelChoice[] = [
      { id: 'gemini-3-flash', name: 'Gemini 3 Flash', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'antigravity' },
      { id: 'gpt-5-4', name: 'GPT 5.4', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'codex' },
    ];
    const { rerender } = render(
      <RulesSheet
        {...props({
          rewrite: { enabled: true, model: 'gpt-5-4', pool: CLAUDE_PLAN_POOL_ID },
          rewriteModels: partialModels,
          rewritePools: [{ id: CLAUDE_PLAN_POOL_ID, name: '' }],
        })}
      />,
    );
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Personal pool');
    fireEvent.click(planModelButton());
    const harnessGroup = await screen.findByRole('group', { name: 'Harness' });
    expect(Array.from(harnessGroup.querySelectorAll('button')).map((b) => b.textContent)).toEqual(['Codex', 'Antigravity']);
    fireEvent.click(screen.getByRole('radio', { name: 'GPT 5.4' }));

    // Old server without `runtime` metadata on personal models: Claude-only, no Harness segmented control.
    reopen(rerender, {
      readSeq: 2,
      rewriteReadSeq: 2,
      rewrite: { enabled: true, model: 'claude-haiku-4-5', pool: CLAUDE_PLAN_POOL_ID },
      rewriteModels: [
        { id: 'claude-haiku-4-5', name: 'Haiku', pools: [CLAUDE_PLAN_POOL_ID] },
        { id: 'claude-sonnet-4-5', name: 'Sonnet', pools: [CLAUDE_PLAN_POOL_ID] },
      ],
      rewritePools: [{ id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" }],
    });
    fireEvent.click(planModelButton());
    expect(screen.queryByRole('group', { name: 'Harness' })).toBeNull();
    fireEvent.click(await screen.findByRole('radio', { name: 'Sonnet' }));
    expect(planModelButton().textContent).toBe('Sonnet');
  });

  it('never auto-changes unavailable personal pool or disconnected runtime models, allows text edits and turning off, and restores when available again', async () => {
    const savedPlan: InboxRewriteConfig = { enabled: true, model: 'claude-haiku-4-5', pool: CLAUDE_PLAN_POOL_ID };
    const withoutPlan: InboxRewriteChoice[] = [{ id: 'default', name: 'Tico AI Gateway' }];
    const claudeModels: InboxRewriteModelChoice[] = [
      { id: 'claude-haiku-4-5', name: 'Haiku', pools: [CLAUDE_PLAN_POOL_ID, 'default'], runtime: 'claude' },
      { id: 'gpt-5-mini', name: 'GPT-5 mini', pools: ['default'] },
    ];
    saveRules.mockImplementation(async (rules: string | undefined, opts?: { rewrite?: InboxRewriteConfig }) => ({
      rules: rules ?? 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2, rewrite: opts?.rewrite ?? savedPlan,
    }));
    const { rerender } = render(
      <RulesSheet {...props({ rewrite: savedPlan, rewriteModels: claudeModels, rewritePools: withoutPlan })} />,
    );

    // Unavailable personal pool is never auto-changed to Gateway; Model waits for a valid pool.
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Choose a pool');
    const modelSelect = screen.getByRole('combobox', { name: /Model/ });
    expect(modelSelect.textContent).toBe('Choose a pool first');
    expect(modelSelect.hasAttribute('disabled')).toBe(true);
    expect(screen.getByText(PERSONAL_PLAN_NOTE)).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toMatch(/Personal pool.*available/i);

    // Independent rules text edit is allowed and omits rewrite so stored personal pool preference stays intact.
    fireEvent.change(box('Hide'), { target: { value: 'Spam\nPromo' } });
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saveRules).toHaveBeenCalledWith('Hide:\nSpam\nPromo'));

    // Turning off is allowed and preserves the unavailable pool/model verbatim.
    reopen(rerender, { readSeq: 3, rewrite: savedPlan, rewriteModels: claudeModels, rewritePools: withoutPlan, rewriteReadSeq: 3 });
    await setMode('Off');
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenLastCalledWith(undefined, {
        rewrite: { ...savedPlan, enabled: false, summarize_all: false },
        expected_rewrite: savedPlan,
      }),
    );

    // Re-enabling while still unavailable keeps personal pool (no paid fallback) and blocks Save.
    reopen(rerender, { readSeq: 4, rewrite: { ...savedPlan, enabled: false }, rewriteModels: claudeModels, rewritePools: withoutPlan, rewriteReadSeq: 4 });
    await setMode('Summarize unclear items');
    expect(screen.getByRole('alert').textContent).toMatch(/Personal pool.*available/i);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);

    // Once personal pool returns, reopening and re-enabling restores pool + model with no alert.
    reopen(rerender, { readSeq: 5, rewrite: { ...savedPlan, enabled: false }, rewriteModels: claudeModels, rewritePools: POOLS, rewriteReadSeq: 5 });
    await setMode('Summarize unclear items');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
    expect(planModelButton().textContent).toBe('Haiku');
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenLastCalledWith(undefined, {
        rewrite: savedPlan,
        expected_rewrite: { ...savedPlan, enabled: false },
      }),
    );

    // Partial runtime disconnect: saved Codex model on active personal pool is never silently replaced, allows turning off, and blocks re-enable until user picks a connected model.
    const savedCodex: InboxRewriteConfig = { enabled: true, model: 'gpt-5-4', pool: CLAUDE_PLAN_POOL_ID };
    reopen(rerender, {
      readSeq: 6,
      rewrite: savedCodex,
      rewriteModels: claudeModels,
      rewritePools: POOLS,
      rewriteReadSeq: 6,
    });
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
    expect(planModelButton().textContent).toBe('Choose a model');
    expect(screen.getByRole('alert').textContent).toMatch(/gpt-5-4/i);
    await setMode('Off');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenLastCalledWith(undefined, {
        rewrite: { ...savedCodex, enabled: false, summarize_all: false },
        expected_rewrite: savedCodex,
      }),
    );

    // Re-enabling preserves disconnected Codex model and blocks Save until user picks a connected Claude model.
    reopen(rerender, {
      readSeq: 7,
      rewrite: { ...savedCodex, enabled: false },
      rewriteModels: claudeModels,
      rewritePools: POOLS,
      rewriteReadSeq: 7,
    });
    await setMode('Summarize unclear items');
    expect(screen.getByRole('alert').textContent).toMatch(/gpt-5-4/i);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(planModelButton());
    fireEvent.click(await screen.findByRole('radio', { name: 'Haiku' }));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false);
  });

  it('shows no hardcoded fake choices when backend provides none, handles pools with no compatible models, and retries load errors', async () => {
    const onRetryRewrite = vi.fn();
    const { rerender } = render(
      <RulesSheet
        {...props({
          rewrite: undefined,
          rewriteReadSeq: 0,
          rewriteError: true,
          onRetryRewrite,
        })}
      />,
    );
    expect(summaries().hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(onRetryRewrite).toHaveBeenCalledTimes(1);

    rerender(
      <RulesSheet
        {...props({
          rewrite: { enabled: false, model: '', pool: '' },
          rewriteModels: [],
          rewritePools: [],
          rewriteReadSeq: 1,
        })}
      />,
    );
    await setMode('Summarize unclear items');
    const poolSelect = screen.getByRole('combobox', { name: /Pool/ });
    const modelSelect = screen.getByRole('combobox', { name: /Model/ });
    expect(poolSelect.textContent).toBe('No pools available');
    expect(modelSelect.textContent).toBe('No models available');
    expect(poolSelect.hasAttribute('disabled')).toBe(true);
    expect(modelSelect.hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('alert').textContent).toMatch(/No pools or models available/i);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);

    // A pool with zero compatible models disables Model and blocks Save.
    reopen(rerender, {
      readSeq: 2,
      rewrite: { enabled: false, model: '', pool: '' },
      rewriteModels: [{ id: 'other-only', name: 'Other', pools: ['other'] }],
      rewritePools: [{ id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" }],
      rewriteReadSeq: 2,
    });
    await setMode('Summarize unclear items');
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
    expect(planModelButton().textContent).toBe('No compatible models');
    expect(planModelButton().hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('alert').textContent).toMatch(/No compatible models/i);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
  });

  it('protects dirty rewrite drafts, ignores stale rewrite reads, and never flips a disabled draft on stale save', async () => {
    saveRules.mockResolvedValueOnce({
      rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2,
      rewrite: { enabled: true, model: 'claude-sonnet-4-5', pool: 'default' },
    });
    const { rerender } = render(<RulesSheet {...props({ rewrite: undefined, rewriteReadSeq: 0, rewriteLoading: true })} />);
    expect(summaries().hasAttribute('disabled')).toBe(true);

    rerender(<RulesSheet {...props({ readSeq: 2, rewriteReadSeq: 2 })} />);
    await setMode('Summarize unclear items');
    await pick('Model', 'Sonnet');
    rerender(<RulesSheet {...props({ readSeq: 2, rewriteReadSeq: 2, rewriteModels: [...MODELS, { id: 'm3', name: 'M3' }] })} />);
    expect(summaries().textContent).toBe('Summarize unclear items');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Sonnet');

    // Save at after_read=2 (order 2.5): stale rewriteReadSeq=2 on reopen is ignored; rewriteReadSeq=4 supersedes.
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    reopen(rerender, { readSeq: 3, rewriteReadSeq: 2 });
    expect(summaries().textContent).toBe('Summarize unclear items');

    reopen(rerender, { readSeq: 4, rewriteReadSeq: 4 });
    expect(summaries().textContent).toBe('Off');

    // A stale save resolving after a newer disabled read must never flip the disabled draft back on.
    let resolveStale!: (value: unknown) => void;
    saveRules.mockImplementationOnce(() => new Promise((r) => { resolveStale = r; }));
    fireEvent.change(box('Hide'), { target: { value: 'Spam\nCold' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    rerender(<RulesSheet {...props({ readSeq: 5, rewrite: OFF, rewriteReadSeq: 5 })} />);
    await act(async () => {
      resolveStale({
        rules: 'Hide:\nSpam\nCold', previous_rules: '', can_revert: true, after_read: 4,
        rewrite: { enabled: true, model: 'tico-low-1.0', pool: CLAUDE_PLAN_POOL_ID },
      });
    });
    expect(summaries().textContent).toBe('Off');
  });

  it('binds expected_rewrite to filledRewrite even after background updates and resolves 409 conflicts on reopen', async () => {
    const startOn: InboxRewriteConfig = { enabled: true, model: 'tico-low-1.0', pool: 'default' };
    const disabledElsewhere: InboxRewriteConfig = { enabled: false, model: 'tico-low-1.0', pool: 'default' };
    const onOpenChange = vi.fn();
    saveRules.mockRejectedValueOnce(
      new ApiError(409, 'revision', 'Your LLM rewrite settings changed in another session: reopen Inbox rules and try again'),
    );
    const { rerender } = render(<RulesSheet {...props({ open: true, onOpenChange, rewrite: startOn, rewriteReadSeq: 1 })} />);

    // User begins editing from startOn; meanwhile another tab disables rewrites and a background read lands.
    await pick('Pool', "Ada's pool");
    rerender(<RulesSheet {...props({ open: true, onOpenChange, rewrite: disabledElsewhere, rewriteReadSeq: 2 })} />);

    // Save sends expected_rewrite bound to filledRewrite (startOn), never the newer server update (disabledElsewhere).
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenCalledWith(undefined, {
        rewrite: { enabled: true, model: 'tico-low-1.0', pool: CLAUDE_PLAN_POOL_ID },
        expected_rewrite: startOn,
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        text: "Couldn't save your rules",
        name: 'Your LLM rewrite settings changed in another session: reopen Inbox rules and try again',
        kind: 'failed',
      }),
    );
    expect(onOpenChange).not.toHaveBeenCalled();

    // Closing and reopening adopts the latest server state and lets a fresh intentional save succeed.
    reopen(rerender, { onOpenChange, rewrite: disabledElsewhere, rewriteReadSeq: 2 });
    expect(summaries().textContent).toBe('Off');
    const nextOn: InboxRewriteConfig = { enabled: true, model: 'tico-low-1.0', pool: CLAUDE_PLAN_POOL_ID };
    saveRules.mockResolvedValueOnce({ rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 3, rewrite: nextOn });
    await setMode('Summarize unclear items');
    await pick('Pool', "Ada's pool");
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(saveRules).toHaveBeenLastCalledWith(undefined, {
        rewrite: nextOn,
        expected_rewrite: disabledElsewhere,
      }),
    );
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it('saves each of the three modes, says so outright when leaving Summarize all, and shows the picker for both that are on', async () => {
    saveRules.mockImplementation(async (rules: string | undefined, opts?: { rewrite?: InboxRewriteConfig }) => ({
      rules: rules ?? 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2, rewrite: opts?.rewrite,
    }));
    const save = async () => act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    const all: InboxRewriteConfig = { enabled: true, model: 'claude-sonnet-4-5', pool: 'human:u1', summarize_all: true };

    // Off to All keeps the saved pool and model.
    const { rerender } = render(<RulesSheet {...props({ rewrite: { ...all, enabled: false, summarize_all: false } })} />);
    expect(summaries().textContent).toBe('Off');
    expect(screen.queryByRole('combobox', { name: /Pool/ })).toBeNull();
    await setMode('Summarize all');
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Your API keys');
    expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Sonnet');
    await save();
    expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: all, expected_rewrite: { ...all, enabled: false, summarize_all: false } }]);

    // All to unclear is a change by itself, and is sent as false, not left out.
    reopen(rerender, { readSeq: 3, rewriteReadSeq: 3, rewrite: all });
    expect(summaries().textContent).toBe('Summarize all');
    expect(saveHeld()).toBe(true);
    await setMode('Summarize unclear items');
    expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Your API keys');
    await save();
    expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: { ...all, summarize_all: false }, expected_rewrite: all }]);

    // All to Off as well.
    reopen(rerender, { readSeq: 4, rewriteReadSeq: 4, rewrite: all });
    await setMode('Off');
    expect(screen.queryByRole('combobox', { name: /Pool/ })).toBeNull();
    await save();
    expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: { ...all, enabled: false, summarize_all: false }, expected_rewrite: all }]);
  });

  it('reads a config from before Summarize all as unclear-only or Off, and never adds the field unless All is chosen', async () => {
    const legacy: InboxRewriteConfig = { enabled: true, model: 'tico-low-1.0', pool: 'default' };
    saveRules.mockResolvedValueOnce({ rules: 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2, rewrite: { ...legacy, model: 'claude-sonnet-4-5' } });
    const { rerender } = render(<RulesSheet {...props({ rewrite: legacy })} />);
    expect(summaries().textContent).toBe('Summarize unclear items');
    await setMode('Summarize all');
    expect(saveHeld()).toBe(false);
    await setMode('Summarize unclear items');
    expect(saveHeld()).toBe(true);
    await pick('Model', 'Sonnet');
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: { ...legacy, model: 'claude-sonnet-4-5' }, expected_rewrite: legacy }]);

    // A saved Off is shown as Off, with nothing suggested over it, even one that remembers All.
    for (const [i, rewrite] of [OFF, { ...OFF, summarize_all: true }].entries()) {
      reopen(rerender, { readSeq: 3 + i, rewriteReadSeq: 3 + i, rewrite });
      expect(summaries().textContent).toBe('Off');
      expect(screen.queryByText(/not on yet/i)).toBeNull();
      expect(saveHeld()).toBe(true);
    }
  });

  describe('never set up', () => {
    // The server's placeholder pool is not connected here, so the sheet picks the personal plan on Sonnet 5.6.
    const never = {
      rewrite: OFF,
      rewriteUnset: true,
      rewriteModels: [
        { id: 'claude-haiku-5-5', name: 'Claude Haiku 5.5', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'claude' },
        { id: 'claude-sonnet-5-6', name: 'Claude Sonnet 5.6', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'claude' },
      ],
      rewritePools: [{ id: CLAUDE_PLAN_POOL_ID, name: "Ada's pool" }],
    };
    const ON: InboxRewriteConfig = { enabled: true, model: 'claude-sonnet-5-6', pool: CLAUDE_PLAN_POOL_ID, summarize_all: true };
    const EXPLICIT_OFF: InboxRewriteConfig = { ...OFF, summarize_all: false };
    const save = async () => act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    const answerSaves = () =>
      saveRules.mockImplementation(async (rules: string | undefined, opts?: { rewrite?: InboxRewriteConfig }) => ({
        rules: rules ?? 'Hide:\nSpam', previous_rules: '', can_revert: true, after_read: 2,
        rewrite: opts?.rewrite ?? OFF, ...(opts?.rewrite ? {} : { rewrite_unset: true }),
      }));

    it('shows Summarize all on a provider that works, and one tap on Save turns it on', async () => {
      answerSaves();
      const { rerender } = render(<RulesSheet {...props({ ...never, onResort: vi.fn() })} />);
      expect(summaries().textContent).toBe('Summarize all');
      expect(planModelButton().textContent).toBe('Claude Sonnet 5.6');
      expect(screen.getByText(/not on yet/i)).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Re-sort' }).hasAttribute('disabled')).toBe(false);
      await save();
      expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: ON, expected_rewrite: OFF, expected_rewrite_unset: true }]);

      // Reopened over the read from before the save: saved, with nothing left to save.
      reopen(rerender, { ...never, readSeq: 1, rewriteReadSeq: 1 });
      expect(summaries().textContent).toBe('Summarize all');
      expect(screen.queryByText(/not on yet/i)).toBeNull();
      expect(saveHeld()).toBe(true);

      // A later change is no longer a first setup.
      await setMode('Summarize unclear items');
      await save();
      expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: { ...ON, summarize_all: false }, expected_rewrite: ON }]);
    });

    describe('with the Gateway connected as well', () => {
      const both = {
        ...never,
        rewriteModels: [{ id: 'tico-low-1.0', name: 'Haiku (Gateway)', pools: ['default'] }, ...never.rewriteModels],
        rewritePools: [...never.rewritePools, { id: 'default', name: 'Tico AI Gateway' }],
      };
      const expected = { expected_rewrite: OFF, expected_rewrite_unset: true };

      it('suggests the personal plan on Sonnet 5.6, not the placeholder Gateway', async () => {
        answerSaves();
        render(<RulesSheet {...props(both)} />);
        expect(summaries().textContent).toBe('Summarize all');
        expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe("Ada's pool");
        expect(planModelButton().textContent).toBe('Claude Sonnet 5.6');
        await save();
        expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: ON, ...expected }]);
      });

      it('keeps to the personal plan when unclear-only is picked first, or after Off', async () => {
        answerSaves();
        const unclear: InboxRewriteConfig = { enabled: true, model: ON.model, pool: ON.pool };
        const { unmount } = render(<RulesSheet {...props(both)} />);
        await setMode('Summarize unclear items');
        await save();
        expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: unclear, ...expected }]);
        unmount();

        render(<RulesSheet {...props(both)} />);
        await setMode('Off');
        await setMode('Summarize unclear items');
        await save();
        expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: unclear, ...expected }]);
      });

      it('keeps a Gateway the person picked through Off and back, and saves a first Off as it was', async () => {
        answerSaves();
        const { unmount } = render(<RulesSheet {...props(both)} />);
        await pick('Pool', 'Tico AI Gateway');
        await setMode('Off');
        await setMode('Summarize all');
        await save();
        expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: { ...OFF, enabled: true, summarize_all: true }, ...expected }]);
        unmount();

        render(<RulesSheet {...props(both)} />);
        await setMode('Off');
        await save();
        expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: EXPLICIT_OFF, ...expected }]);
      });

      it('never moves a saved Gateway setting to the personal plan', async () => {
        render(<RulesSheet {...props({ ...both, rewriteUnset: false })} />);
        expect(summaries().textContent).toBe('Off');
        await setMode('Summarize all');
        expect(screen.getByRole('combobox', { name: /Pool/ }).textContent).toBe('Tico AI Gateway');
        expect(screen.getByRole('combobox', { name: /Model/ }).textContent).toBe('Haiku (Gateway)');
      });
    });

    it('never turns on with a rules edit alone, and still offers it after', async () => {
      answerSaves();
      const { rerender } = render(<RulesSheet {...props(never)} />);
      fireEvent.change(box('Hide'), { target: { value: 'Receipts' } });
      expect(screen.getByText(/leaves summaries off/i)).toBeTruthy();
      await save();
      expect(saveRules.mock.lastCall).toStrictEqual(['Hide:\nReceipts']);
      reopen(rerender, { ...never, readSeq: 1, rewriteReadSeq: 1 });
      expect(summaries().textContent).toBe('Summarize all');
      expect(saveHeld()).toBe(false);

      // A setting the person did change goes with the rules edit.
      fireEvent.change(box('Hide'), { target: { value: 'Ads' } });
      await setMode('Summarize unclear items');
      await save();
      expect(saveRules.mock.lastCall).toStrictEqual([
        'Hide:\nAds',
        { rewrite: { enabled: true, model: 'claude-sonnet-5-6', pool: CLAUDE_PLAN_POOL_ID }, expected_rewrite: OFF, expected_rewrite_unset: true },
      ]);
    });

    it('saves a first explicit Off, and shows it as Off from then on', async () => {
      answerSaves();
      const { rerender } = render(<RulesSheet {...props(never)} />);
      await setMode('Off');
      expect(screen.queryByRole('combobox', { name: /Pool/ })).toBeNull();
      expect(saveHeld()).toBe(false);
      await save();
      expect(saveRules.mock.lastCall).toStrictEqual([undefined, { rewrite: EXPLICIT_OFF, expected_rewrite: OFF, expected_rewrite_unset: true }]);
      for (const seen of [{ rewriteReadSeq: 1 }, { rewriteReadSeq: 3, rewriteUnset: false }]) {
        reopen(rerender, { ...never, ...seen });
        expect(summaries().textContent).toBe('Off');
        expect(saveHeld()).toBe(true);
      }
    });

    it('drops the suggestion when a read says a setting was saved elsewhere, and makes none with no provider', () => {
      const { rerender } = render(<RulesSheet {...props(never)} />);
      rerender(<RulesSheet {...props({ ...never, rewriteUnset: false, rewriteReadSeq: 2 })} />);
      expect(summaries().textContent).toBe('Off');
      expect(saveHeld()).toBe(true);
      reopen(rerender, { ...never, rewriteModels: [], rewritePools: [], rewriteReadSeq: 3 });
      expect(summaries().textContent).toBe('Off');
      expect(screen.queryByRole('alert')).toBeNull();
      expect(saveHeld()).toBe(true);
    });
  });

  it('closes PlanModelField popup state when disabled on mobile so it does not reopen once re-enabled', async () => {
    const planModels: InboxRewriteModelChoice[] = [
      { id: 'claude-haiku-5-5', name: 'Claude Haiku 5.5', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'claude' },
      { id: 'gpt-6-luna', name: 'GPT 6 Luna', pools: [CLAUDE_PLAN_POOL_ID], runtime: 'codex' },
    ];
    const savedPlan: InboxRewriteConfig = { enabled: true, model: 'claude-haiku-5-5', pool: CLAUDE_PLAN_POOL_ID };
    document.documentElement.dataset.layout = 'cards';
    try {
      const { rerender } = render(
        <RulesSheet {...props({ rewrite: savedPlan, rewriteModels: planModels, rewritePools: POOLS })} />,
      );
      fireEvent.click(planModelButton());
      expect(await screen.findByRole('radiogroup', { name: 'Model' })).toBeTruthy();

      // Models temporarily drop out, disabling the field while the sheet stays open -> popup closes.
      rerender(
        <RulesSheet
          {...props({ rewrite: savedPlan, rewriteModels: [], rewritePools: POOLS, rewriteReadSeq: 2 })}
        />,
      );
      expect(planModelButton().hasAttribute('disabled')).toBe(true);
      expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull();

      // Models return -> popup stays closed rather than reopening spontaneously.
      rerender(
        <RulesSheet
          {...props({ rewrite: savedPlan, rewriteModels: planModels, rewritePools: POOLS, rewriteReadSeq: 3 })}
        />,
      );
      expect(planModelButton().hasAttribute('disabled')).toBe(false);
      expect(screen.queryByRole('radiogroup', { name: 'Model' })).toBeNull();
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });
});
