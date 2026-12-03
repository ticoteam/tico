import type { ReactNode } from 'react';
import { Fault } from '@/kit/Fault';
import { Icon, type IconName } from '@/kit/Icon';
import './DidLine.css';

export type DidLineProps = {
  /** What was done, past tense, a few words ("Opened Finance"). */
  text: string;
  /** Its mark: the done tick unless given. */
  icon?: IconName;
  /** Who did it, in place of the mark: a 22 `<Avatar>` (system/shell.js did(text, icon, by)). */
  face?: ReactNode;
  /** Who finished it, after the mark: a 16 `<Avatar>` (Tico's ✓ line for a task someone else finished). */
  by?: ReactNode;
  /** It could not be done: the fault mark, the words in ink. */
  fault?: boolean;
  /** A task finished: the tick in the done green. */
  done?: boolean;
  /** Its words are a status a screen reader says when the line comes (`role="status"`, polite). */
  status?: boolean;
};

/** One quiet line for each thing done (shell.css `.did`). No Undo in the first build. */
export function DidLine({ text, icon = 'check', face, by, fault = false, done = false, status = false }: DidLineProps) {
  return (
    <div className={fault ? 'did is-fault' : done ? 'did is-done' : 'did'}>
      {face && !fault ? face : <span className="did-ico">{fault ? <Fault label="Could not do it" /> : <Icon name={icon} />}</span>}
      {by && !fault && !face ? by : null}
      <span role={status ? 'status' : undefined}>{text}</span>
    </div>
  );
}
