import { useState } from 'react';
import type { InboxRuleSections } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { toast } from '@/kit/Toast';
import { revertRules, saveRuleSections } from './queries';

/** What hiding does not reach: pull hiding changes this list alone. */
export const PUSH_NOTE = 'Pull hiding does not silence mobile or Slack push notifications — use Mute or a Push rule for that.';

/** One box per section, in the order the server writes them; `other` is shown only while it holds words. */
const BOXES = [
  { part: 'prioritize', label: 'Prioritize', placeholder: 'Customers and investors. Anything about contracts or payments.' },
  { part: 'deprioritize', label: 'Deprioritize', placeholder: 'Internal FYI threads. Calendar notices.' },
  { part: 'hide', label: 'Hide', placeholder: 'Newsletters, receipts and cold sales pitches.' },
] as const;

export interface RulesSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sections: InboxRuleSections;
  previous: string | null;
  canRevert: boolean;
}

const same = (a: InboxRuleSections, b: InboxRuleSections) =>
  a.prioritize === b.prioritize && a.deprioritize === b.deprioritize && a.hide === b.hide && a.other === b.other;

/** The person's Inbox Rules: a box each for what to rank higher, lower and hide, and the words of older rules written
    under no heading, kept until they move or clear them. Each save keeps the text it replaced, so one press puts the
    previous rules back. */
export function RulesSheet({ open, onOpenChange, sections, previous, canRevert }: RulesSheetProps) {
  const [draft, setDraft] = useState(sections);
  const [busy, setBusy] = useState(false);
  const save = async (send: () => Promise<{ rule_sections: InboxRuleSections }>, done: string) => {
    setBusy(true);
    try {
      const saved = await send();
      setDraft(saved.rule_sections);
      toast({ text: done });
      onOpenChange(false);
    } catch {
      toast({ text: "Couldn't save your rules", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  const edit = (part: keyof InboxRuleSections) => (value: string) => setDraft((d) => ({ ...d, [part]: value }));
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (o) setDraft(sections);
        onOpenChange(o);
      }}
      title="Inbox rules"
      description="Say what to prioritize, deprioritize, or hide in your Inbox. Hidden items stay in Hidden."
      actions={
        <>
          {canRevert && (
            <Button disabled={busy} onClick={() => void save(() => revertRules(previous ?? ''), 'Previous rules back')}>
              Revert rules
            </Button>
          )}
          <Button variant="primary" busy={busy} disabled={same(draft, sections)} onClick={() => void save(() => saveRuleSections(draft), 'Rules saved')}>
            Save
          </Button>
        </>
      }
    >
      <div className="ibx-rules">
        {BOXES.map(({ part, label, placeholder }) => (
          <Field key={part} label={label} area value={draft[part]} onValueChange={edit(part)} placeholder={placeholder} />
        ))}
        {(sections.other || draft.other) && (
          <Field label="Other (from your earlier rules)" area value={draft.other} onValueChange={edit('other')} />
        )}
      </div>
      <p className="ibx-note">{PUSH_NOTE}</p>
    </Dialog>
  );
}
