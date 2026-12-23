import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { run } from '@/actions';
import { meQuery, useActorIdentity, useNaming } from '@/data';
import { IconButton } from '@/kit/IconButton';
import { toast } from '@/kit/Toast';
import { Tooltip, TooltipGroup } from '@/kit/Tooltip';
import { idWords } from '@/lib/actors';
import { EditableTitle } from '@/pagekinds/_parts';
import { DETAILS, failedToast } from './model';
import { onWhom } from './Facts';
import { MoreMenu, supportsNotifyDone, toggleNotifyDone } from './Head';
import { Face, isActor } from './parts';
import type { TaskData } from './queries';
import { COMMENTS, type View } from './shell';
import { StageCrumb } from './StageSheet';

/* The open task's head (paradigms v3.2, task view), over its columns on a computer and its tabs on a phone. A computer
   gives it one line, the title alone with ⋯ and ✕ at the right (the stage is Details' Stage, the list beside it says
   the pipeline), so the columns under it start a row higher. A phone puts the title (renamed in place, two lines at
   most) under the crumb "Dev › Human QA ▾", then Comments | Details, switched by a tap (no swipe between them); with
   the keyboard up the title and the tabs share one compact line, so the message being answered stays in sight. Both
   show who is on it as small faces before ⋯, each named with its roles on hover. */

const TABS: { value: View; label: string }[] = [
  { value: COMMENTS, label: 'Comments' },
  { value: DETAILS, label: 'Details' },
];

/** Comments | Details: two tabs, tap only. */
export function ViewTabs({ view, onView }: { view: View; onView: (view: View) => void }) {
  return (
    <div className="th-tabs" role="tablist" aria-label="Task">
      {TABS.map((x) => (
        <button key={x.value} type="button" role="tab" className="th-tab" aria-selected={view === x.value} onClick={() => view !== x.value && onView(x.value)}>
          {x.label}
        </button>
      ))}
    </div>
  );
}

/** Who is on the task, each once in the order of their first role: who asked, who has it, whom it serves, whom it waits
    on (a teammate only: a wait on a task, a stage or a snooze names nobody). */
export function peopleOn(t: Pick<TaskData, 'requester_id' | 'owner_id' | 'assignee_id' | 'turn'>): { id: string; roles: string[] }[] {
  const out: { id: string; roles: string[] }[] = [];
  const roles: [string, string | null | undefined][] = [
    ['Requester', t.requester_id],
    ['Owner', t.owner_id],
    ['Assignee', t.assignee_id],
    ['Waiting on', t.turn ? onWhom(t.turn) : null],
  ];
  for (const [role, id] of roles) {
    if (!isActor(id)) continue;
    const found = out.find((p) => p.id === id);
    if (found) found.roles.push(role);
    else out.push({ id, roles: [role] });
  }
  return out;
}

/** One face of the head's people, named with its roles ("Ana · Requester, Assignee") on fast hover/focus. */
function OnIt({ id, roles, me }: { id: string; roles: string[]; me: string | undefined }) {
  const a = useActorIdentity(id);
  const naming = useNaming();
  const who = id === me ? 'You' : (a?.name ?? (naming ? '' : idWords(id)));
  const role = roles.join(', ');
  return (
    <Tooltip
      side="bottom"
      label={
        <>
          <b>{who}</b>
          <span>{role}</span>
        </>
      }
    >
      <span className="th-person" role="listitem" tabIndex={0} aria-label={`${role}: ${who}`}>
        <Face id={id} decorative />
      </span>
    </Tooltip>
  );
}

/** The faces of who is on the task, quiet, before ⋯. */
function People({ t }: { t: TaskData }) {
  const me = useQuery(meQuery).data?.id;
  const people = peopleOn(t);
  if (!people.length) return null;
  return (
    <TooltipGroup delay={50}>
      <span className="th-people" role="list" aria-label="People">
        {people.map((p) => (
          <OnIt key={p.id} id={p.id} roles={p.roles} me={me} />
        ))}
      </span>
    </TooltipGroup>
  );
}

export interface TaskHeadProps {
  /** The task, once read; until then only ✕ shows, over the places of what comes. */
  t: TaskData | undefined;
  /** It can't be read (gone, no access): nothing more comes. */
  gone?: boolean;
  view: View;
  onView: (view: View) => void;
  /** ✕: back to wherever the task was opened from. */
  onClose: () => void;
  /** The keyboard is up: one compact line. */
  compact?: boolean;
  /** Comments | Details: a phone's; a computer shows both side by side. */
  tabs?: boolean;
}

/** The task's title, renamed in place: a click (or Enter) opens it, Enter saves, Escape puts it back. */
function Title({ t }: { t: TaskData }) {
  const [renaming, setRenaming] = useState(false);
  const rename = async (title: string) => {
    const r = await run('task.rename', { task: t.id, title }, { via: 'click' });
    if (!r.ok) toast(failedToast(r));
  };
  if (renaming)
    return (
      <h1 className="th-title">
        <EditableTitle
          title={t.title}
          label="Title"
          onDone={(next) => {
            setRenaming(false);
            if (next && next !== t.title) void rename(next);
          }}
        />
      </h1>
    );
  return (
    <h1 className="th-title is-editable" title={t.title} tabIndex={0} onClick={() => setRenaming(true)} onKeyDown={(e) => e.key === 'Enter' && setRenaming(true)}>
      {t.title}
    </h1>
  );
}

/** Bell toggle between People and ⋯ on open pipeline/routine tasks: opt in to hearing the closing Done line in Inbox. */
function NotifyDone({ t }: { t: TaskData }) {
  if (!supportsNotifyDone(t)) return null;
  const on = !!t.notify_done;
  return (
    <IconButton
      icon={on ? 'bellon' : 'bell'}
      label={on ? "You'll be notified when done" : 'Notify me when done'}
      quiet
      on={on}
      className="th-notify"
      onClick={() => toggleNotifyDone(t)}
    />
  );
}

export function TaskHead({ t, gone = false, view, onView, onClose, compact = false, tabs = true }: TaskHeadProps) {
  const close = <IconButton icon="close" label="Close" quiet className="th-close" onClick={onClose} />;
  if (!t)
    return (
      <header className={tabs ? 'th' : 'th is-line'}>
        <div className="th-top">
          <span className="grow" />
          {close}
        </div>
        {/* being read: a phone's title and tabs have their places, so the task under them does not drop as they come */}
        {tabs && !gone && (
          <>
            <div className="th-title" aria-hidden="true">
              {'\u00a0'}
            </div>
            <div className="th-tabs" aria-hidden="true">
              <span className="th-tab" />
            </div>
          </>
        )}
      </header>
    );
  if (compact)
    return (
      <header className="th is-compact">
        <div className="th-top">
          <b className="th-title" title={t.title}>
            {t.title}
          </b>
          <ViewTabs view={view} onView={onView} />
        </div>
      </header>
    );
  if (!tabs)
    return (
      // the stage is Details' Stage; while a preview stands in Details' place, what points at the stage lands here
      <header className="th is-line" data-target-holds={`task-stage:${t.id}`}>
        <div className="th-top">
          <Title key={`title:${t.id}`} t={t} />
          <People t={t} />
          <NotifyDone t={t} />
          <MoreMenu key={`more:${t.id}`} t={t} />
          {close}
        </div>
      </header>
    );
  return (
    <header className="th">
      <div className="th-top">
        <StageCrumb key={`stage:${t.id}`} t={t} />
        <span className="grow" />
        <People t={t} />
        <NotifyDone t={t} />
        <MoreMenu key={t.id} t={t} />
        {close}
      </div>
      <Title key={t.id} t={t} />
      <ViewTabs view={view} onView={onView} />
    </header>
  );
}
