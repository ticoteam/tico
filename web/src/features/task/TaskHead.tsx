import { useState } from 'react';
import { run } from '@/actions';
import { IconButton } from '@/kit/IconButton';
import { toast } from '@/kit/Toast';
import { EditableTitle } from '@/pagekinds/_parts';
import { DETAILS, failedToast } from './model';
import { MoreMenu } from './Head';
import type { TaskData } from './queries';
import { COMMENTS, type View } from './shell';
import { StageCrumb } from './StageSheet';

/* The open task's head (paradigms v3.2, task view), over its columns on a computer and its tabs on a phone. A computer
   gives it one line, the title alone with ⋯ and ✕ at the right (the stage is Details' Stage, the list beside it says
   the pipeline), so the columns under it start a row higher. A phone puts the title (renamed in place, two lines at
   most) under the crumb "Dev › Human QA ▾", then Comments | Details, switched by a tap (no swipe between them); with
   the keyboard up the title and the tabs share one compact line, so the message being answered stays in sight. */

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

export interface TaskHeadProps {
  /** The task, once read; until then only ✕ shows. */
  t: TaskData | undefined;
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

export function TaskHead({ t, view, onView, onClose, compact = false, tabs = true }: TaskHeadProps) {
  const close = <IconButton icon="close" label="Close" quiet className="th-close" onClick={onClose} />;
  if (!t)
    return (
      <header className="th">
        <div className="th-top">
          <span className="grow" />
          {close}
        </div>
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
        <MoreMenu key={t.id} t={t} />
        {close}
      </div>
      <Title key={t.id} t={t} />
      <ViewTabs view={view} onView={onView} />
    </header>
  );
}
