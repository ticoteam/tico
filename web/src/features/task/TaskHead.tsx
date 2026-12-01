import { IconButton } from '@/kit/IconButton';
import { DETAILS } from './model';
import { MoreMenu } from './Head';
import type { TaskData } from './queries';
import { COMMENTS, type View } from './shell';
import { StageCrumb } from './StageSheet';

/* The open task's head on a phone (paradigms v3.2, task view): "Dev › Human QA ▾" with ⋯ and ✕ at the right, the
   title, then Comments | Details, switched by a tap (no swipe between them). With the keyboard up the title and the
   tabs share one compact line, so the message being answered stays in sight. */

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
}

export function TaskHead({ t, view, onView, onClose, compact = false }: TaskHeadProps) {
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
  return (
    <header className="th">
      <div className="th-top">
        <StageCrumb t={t} />
        <span className="grow" />
        <MoreMenu t={t} />
        {close}
      </div>
      <h1 className="th-title" title={t.title}>
        {t.title}
      </h1>
      <ViewTabs view={view} onView={onView} />
    </header>
  );
}
