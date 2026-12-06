import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { toast } from '@/kit/Toast';
import { saveRules } from './queries';

/** What hiding does not reach: pull hiding changes this list alone. */
export const PUSH_NOTE = 'Pull hiding does not silence mobile or Slack push notifications — use Mute or a Push rule for that.';

export interface RulesSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  rules: string;
  previous: string | null;
  canRevert: boolean;
}

/** The person's Inbox Rules: their own words for what to hide from the main list. Each save keeps the text it replaced,
    so one press puts the previous rules back. */
export function RulesSheet({ open, onOpenChange, rules, previous, canRevert }: RulesSheetProps) {
  const [text, setText] = useState(rules);
  const [busy, setBusy] = useState(false);
  const save = async (words: string, done: string) => {
    setBusy(true);
    try {
      const saved = await saveRules(words);
      setText(saved.rules);
      toast({ text: done });
      onOpenChange(false);
    } catch {
      toast({ text: "Couldn't save your rules", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (o) setText(rules);
        onOpenChange(o);
      }}
      title="Inbox rules"
      description="Say in your own words what to hide from your main list. Hidden items stay in Hidden."
      actions={
        <>
          {canRevert && (
            <Button disabled={busy} onClick={() => void save(previous ?? '', 'Previous rules back')}>
              Revert previous rules
            </Button>
          )}
          <Button variant="primary" busy={busy} disabled={text === rules} onClick={() => void save(text, 'Rules saved')}>
            Save
          </Button>
        </>
      }
    >
      <textarea
        className="ibx-rules"
        aria-label="Inbox rules"
        rows={8}
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder="Hide newsletters and receipts. Always show anything from my manager."
      />
      <p className="ibx-note">{PUSH_NOTE}</p>
    </Dialog>
  );
}
