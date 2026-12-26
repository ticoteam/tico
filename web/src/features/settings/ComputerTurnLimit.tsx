import { useId, useState } from 'react';
import { refusalFor } from '@/actions';
import { setComputerTurnLimit, type Computer } from '@/features/team/routing';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { Line } from './parts';

const MODES = [
  { value: 'automatic', label: 'Automatic' },
  { value: 'custom', label: 'Set a limit' },
  { value: 'pause', label: 'Pause' },
] as const;

export function ComputerTurnLimit({ computer, admin }: { computer: Computer; admin: boolean }) {
  const formId = useId();
  const [editing, setEditing] = useState<'custom' | 'pause' | null>(null);
  const [draft, setDraft] = useState('');
  const [invalid, setInvalid] = useState(false);
  const [saving, setSaving] = useState(false);
  const limit = computer.turns_at_once;
  const effective = computer.turn_limit;
  const shown = limit === 0 ? 'Paused' : limit != null ? String(limit) : effective == null ? 'Automatic' : `Automatic (${effective})`;
  const close = () => setEditing(null);

  const save = async (next: number | null) => {
    close();
    setSaving(true);
    try {
      await setComputerTurnLimit(computer.id, next);
    } catch (error) {
      toast(refusalFor(error, "Couldn't save the turn limit"));
    } finally {
      setSaving(false);
    }
  };

  const commitCustom = () => {
    const next = Number(draft);
    if (!/^\d+$/.test(draft.trim()) || next < 1 || next > 256) {
      setInvalid(true);
      return;
    }
    void save(next);
  };
  const cancel = <Button onClick={close}>Cancel</Button>;

  return (
    <>
      <Line label="Turns at once" target="setting:computer-turn-limit">
        {admin ? (
          <Select
            label="Turns at once"
            labelHidden
            look="quiet"
            value={null}
            placeholder={shown}
            options={MODES}
            disabled={saving}
            onValueChange={(mode) => {
              if (mode === 'automatic') void save(null);
              else if (mode === 'pause' && limit !== 0) setEditing(mode);
              else if (mode === 'custom') {
                const current = limit && limit > 0 ? limit : effective;
                setDraft(current && current > 0 ? String(current) : '');
                setInvalid(false);
                setEditing(mode);
              }
            }}
          />
        ) : shown}
      </Line>
      {admin && (
        <>
          <Dialog
            open={editing === 'custom'}
            onOpenChange={(open) => !open && close()}
            title="Turns at once"
            actions={<>{cancel}<Button variant="primary" type="submit" form={formId}>Save</Button></>}
          >
            <form id={formId} noValidate onSubmit={(event) => {
              event.preventDefault();
              commitCustom();
            }}>
              <Field
                label="Limit"
                type="number"
                value={draft}
                error={invalid ? 'Enter 1 to 256' : undefined}
                onValueChange={(value) => {
                  setDraft(value);
                  setInvalid(false);
                }}
                autoFocus
              />
            </form>
          </Dialog>
          <Dialog
            open={editing === 'pause'}
            onOpenChange={(open) => !open && close()}
            title="Pause this computer?"
            description="Running turns finish. No new turns will start on this computer, including turns started by a person’s message."
            alert
            actions={<>{cancel}<Button variant="primary" onClick={() => void save(0)}>Pause</Button></>}
          />
        </>
      )}
    </>
  );
}
