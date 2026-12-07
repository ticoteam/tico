import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { toast } from '@/kit/Toast';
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

/** The rules' sections: a line starting `Prioritize:`, `Deprioritize:` or `Hide:` (any case, words allowed after the
    colon) begins that section; text before the first heading is `other`, so rules written with no heading are all
    `other`, word for word. */
export function parseRules(text: string): RuleSections {
  const found: Record<keyof RuleSections, string[]> = { prioritize: [], deprioritize: [], hide: [], other: [] };
  let current: keyof RuleSections = 'other';
  for (const raw of text.split(/\r?\n/)) {
    let line = raw;
    const heading = HEADING.exec(line);
    if (heading?.[1] !== undefined) {
      current = heading[1].toLowerCase() as keyof RuleSections;
      line = heading[2] ?? '';
      if (!line.trim()) continue;
    }
    found[current].push(line);
  }
  const join = (lines: string[]) => lines.join('\n').trim();
  return { prioritize: join(found.prioritize), deprioritize: join(found.deprioritize), hide: join(found.hide), other: join(found.other) };
}

/** The one text the sections make: `other` as written, then each non-empty box under its heading, a blank line between
    them. `parseRules` reads it back. */
export function composeRules(sections: RuleSections): string {
  const blocks = [sections.other.trim()];
  for (const { part, label } of BOXES) {
    const body = sections[part].trim();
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
}

/** The person's Inbox Rules: a box each for what to rank higher, lower and hide, and the words of older rules written
    under no heading, kept until they move or clear them. Saving sends the one text the boxes make; each save keeps the
    text it replaced, so one press puts the previous rules back. */
export function RulesSheet({ open, onOpenChange, rules, previous, canRevert }: RulesSheetProps) {
  const [draft, setDraft] = useState(() => parseRules(rules));
  const [busy, setBusy] = useState(false);
  const save = async (words: string, done: string) => {
    setBusy(true);
    try {
      const saved = await saveRules(words);
      setDraft(parseRules(saved.rules));
      toast({ text: done });
      onOpenChange(false);
    } catch {
      toast({ text: "Couldn't save your rules", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  const edit = (part: keyof RuleSections) => (value: string) => setDraft((d) => ({ ...d, [part]: value }));
  const stored = parseRules(rules);
  const composed = composeRules(draft);
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (o) setDraft(parseRules(rules));
        onOpenChange(o);
      }}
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
