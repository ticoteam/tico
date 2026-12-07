import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { toast } from '@/kit/Toast';
import type { InboxRules } from '@/api/schema';

type SheetRules = Pick<InboxRules, 'rules' | 'previous_rules' | 'can_revert'>;
import { saveRules } from './queries';

/** What hiding does not reach: pull hiding changes this list alone. */
export const PUSH_NOTE = 'Pull hiding does not silence mobile or Slack push notifications — use Mute or a Push rule for that.';

/** The rules as the sheet's boxes hold them. The server keeps one text; the boxes are headings in it. */
export interface RuleSections {
  prioritize: string;
  deprioritize: string;
  hide: string;
  other: string;
}

/** One box per heading, in the order `composeRules` writes them. */
const BOXES = [
  { part: 'prioritize', label: 'Prioritize', placeholder: 'Customers and investors. Anything about contracts or payments.' },
  { part: 'deprioritize', label: 'Deprioritize', placeholder: 'Internal FYI threads. Calendar notices.' },
  { part: 'hide', label: 'Hide', placeholder: 'Newsletters, receipts and cold sales pitches.' },
] as const;

const HEADING = /^(prioritize|deprioritize|hide)\s*:\s*(.*)$/i;

/** A box's line that reads as a heading once its leading spaces go is written one space further in, so the next read
    keeps it in its box with the spaces it had. */
const asText = (line: string) => (HEADING.test(line.trimStart()) ? ` ${line}` : line);

/** Set before the Other box's first line when that line reads as a heading, so the next read keeps it in Other. A zero
    width space: the server trims the text it stores (`put_inbox_rules`), and neither its trim nor JavaScript's removes
    this character, while a reader of the rules does not see it. */
const KEEP_TEXT = '\u200b';

/** The rules' sections: a line starting `Prioritize:`, `Deprioritize:` or `Hide:` (any case, words allowed after the
    colon) begins that section; text before the first heading is `other`, so rules written with no heading are all
    `other`, word for word. A heading-like line set in by a space is text of the section it is in, read one space less,
    and a first line that starts with `KEEP_TEXT` is `other` text without it. */
export function parseRules(text: string): RuleSections {
  const found: Record<keyof RuleSections, string[]> = { prioritize: [], deprioritize: [], hide: [], other: [] };
  let current: keyof RuleSections = 'other';
  const kept = text.startsWith(KEEP_TEXT);
  for (const [i, raw] of (kept ? text.slice(KEEP_TEXT.length) : text).split(/\r?\n/).entries()) {
    let line = raw;
    const heading = kept && i === 0 ? null : HEADING.exec(line);
    if (heading?.[1] !== undefined) {
      current = heading[1].toLowerCase() as keyof RuleSections;
      line = heading[2] ?? '';
      if (!line.trim()) continue;
    } else if (line.startsWith(' ') && HEADING.test(line.trimStart())) line = line.slice(1);
    found[current].push(line);
  }
  const join = (lines: string[]) => lines.join('\n').trim();
  return { prioritize: join(found.prioritize), deprioritize: join(found.deprioritize), hide: join(found.hide), other: join(found.other) };
}

/** The one text the sections make: `other` as written, then each non-empty box under its heading, a blank line between
    them, any heading-like line set one space in, except the first line of `other`, which gets `KEEP_TEXT` in place
    of that space. `parseRules` reads it back. */
export function composeRules(sections: RuleSections): string {
  const text = (part: keyof RuleSections) => sections[part].trim().split('\n').map(asText).join('\n');
  // `other` is trimmed first, so a leading space is the escape `asText` added; `KEEP_TEXT` takes its place, keeping the
  // length the server limits (`RULES_MAX`) the same.
  const other = text('other');
  const blocks = [other.startsWith(' ') ? `${KEEP_TEXT}${other.slice(1)}` : other];
  for (const { part, label } of BOXES) {
    const body = text(part);
    if (body) blocks.push(`${label}:\n${body}`);
  }
  return blocks.filter(Boolean).join('\n\n');
}

export interface RulesSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  rules: string;
  previous: string | null;
  canRevert: boolean;
  /** The number of the read that brought these rules, in the order reads started (`read_seq`); 0 while loading. */
  readSeq: number;
}

/** The person's Inbox Rules: a box each for what to rank higher, lower and hide, and the words of older rules written
    under no heading, kept until they move or clear them. Saving sends the one text the boxes make; each save keeps the
    text it replaced, so one press puts the previous rules back. */
export function RulesSheet({ open, onOpenChange, rules: read, previous: readPrevious, canRevert: readCanRevert, readSeq }: RulesSheetProps) {
  // The newest word on the rules this sheet has seen, by when it was asked for: a read by the number it started with, a
  // save just past every read started before its answer came. So the page's read that lags a save, a view still
  // loading (0) or read before the save, and a Refresh sent before the save that lands after it never replace the save;
  // a read started after it does, even when its text matches the older one (another session put those rules back), and
  // nothing older brings the save back after that.
  // Only the parts a read gives: the save's answer also says why nothing is hidden, which the sheet does not show.
  const [newest, setNewest] = useState<{ answer: SheetRules; order: number } | null>(null);
  const fromRead = readSeq > (newest?.order ?? 0) ? { answer: { rules: read, previous_rules: readPrevious, can_revert: readCanRevert }, order: readSeq } : null;
  if (fromRead) setNewest(fromRead);
  const known = fromRead ?? newest;
  const rules = known ? known.answer.rules : read;
  const previous = known ? known.answer.previous_rules : readPrevious;
  const canRevert = known ? known.answer.can_revert : readCanRevert;
  // The page opens the sheet through `open`, which the dialog's onOpenChange never reports, and its rules arrive after
  // the sheet first mounts: each opening starts from the saved rules, and newer rules show whenever the boxes say what
  // they were last filled with (`filled`), so a character typed and deleted while the Inbox loads keeps nothing back.
  const [filled, setFilled] = useState(rules);
  const [draft, setDraft] = useState(() => parseRules(rules));
  const [wasOpen, setWasOpen] = useState(open);
  const reopened = open && !wasOpen;
  if (wasOpen !== open) setWasOpen(open);
  const untouched = composeRules(draft) === composeRules(parseRules(filled));
  if (reopened || (untouched && filled !== rules)) {
    setFilled(rules);
    setDraft(parseRules(rules));
  }
  const [busy, setBusy] = useState(false);
  const save = async (words: string, done: string) => {
    setBusy(true);
    try {
      const saved = await saveRules(words);
      const order = saved.after_read + 0.5;
      setNewest((had) => (had && had.order > order ? had : { answer: saved, order }));
      setFilled(saved.rules);
      setDraft(parseRules(saved.rules));
      toast({ text: done });
      onOpenChange(false);
    } catch {
      toast({ text: "Couldn't save your rules", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  const edit = (part: keyof RuleSections) => (value: string) => {
    setDraft((d) => ({ ...d, [part]: value }));
  };
  const stored = parseRules(rules);
  const composed = composeRules(draft);
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Inbox rules"
      description="Say what to prioritize, deprioritize, or hide in your Inbox. Hidden items stay in Hidden."
      actions={
        <>
          {canRevert && (
            <Button disabled={busy} onClick={() => void save(previous ?? '', 'Previous rules back')}>
              Revert rules
            </Button>
          )}
          <Button variant="primary" busy={busy} disabled={composed === composeRules(stored)} onClick={() => void save(composed, 'Rules saved')}>
            Save
          </Button>
        </>
      }
    >
      <div className="ibx-rules">
        {BOXES.map(({ part, label, placeholder }) => (
          <Field key={part} label={label} area value={draft[part]} onValueChange={edit(part)} placeholder={placeholder} />
        ))}
        {(stored.other || draft.other) && (
          <Field label="Other (from your earlier rules)" area value={draft.other} onValueChange={edit('other')} />
        )}
      </div>
      <p className="ibx-note">{PUSH_NOTE}</p>
    </Dialog>
  );
}
