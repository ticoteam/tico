import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Popover } from '@/kit/Popover';
import { PeoplePick } from './PeoplePick';
import { press, useTicoMeet } from './parts';

/** The head's Start call (t-cal-pick): a picker under the filled call button; on a phone, and from the menu's Call, the same
    pick as a sheet. Nobody picked is a call with Tico. */
export function StartCall({ open, onOpenChange, sheet }: { open: boolean; onOpenChange: (open: boolean) => void; sheet?: boolean }) {
  const [who, setWho] = useState<string[]>([]);
  const meet = useTicoMeet();
  const set = (o: boolean) => {
    onOpenChange(o);
    if (!o) setWho([]);
  };
  const pick = (
    <>
      <PeoplePick value={who} onChange={setWho} tico autoFocus />
      {meet.reason && <p role="status">{meet.reason}</p>}
    </>
  );
  const go = (
    <Button
      variant="primary"
      className={sheet ? undefined : 'pop-go'}
      disabled={!meet.available}
      busy={meet.isPending}
      onClick={() => {
        set(false);
        void press('calls.start', { with: who });
      }}
    >
      {who.length ? 'Start call' : 'Call Tico'}
    </Button>
  );
  if (sheet)
    return (
      <Dialog open={open} onOpenChange={set} title="Start call" actions={go}>
        {open && pick}
      </Dialog>
    );
  return (
    <Popover
      className="pop call-pick"
      label="Start call"
      open={open}
      onOpenChange={set}
      align="end"
      trigger={
        <Button variant="primary" icon="call" className="cal-call" aria-haspopup="dialog" aria-label="Start call" title="Start call">
          {null}
        </Button>
      }
    >
      {pick}
      {go}
    </Popover>
  );
}
