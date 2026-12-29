import { useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useState } from 'react';
import { chatGone, Outline, StatusDots, VisibilityChip, visibilityText } from '@/conversation';
import { ThreadCallHead } from '@/features/calls/exports';
import { taskDetailQuery } from '@/features/task/exports';
import { Count } from '@/kit/Count';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { MenuItem, MenuRule } from '@/kit/Menu';
import { ItemHead, PageMore } from '@/pagekinds';
import { Browse } from './Browse';
import { AddPeople, Members } from './Members';
import { isDm, othersOf, tasksAgentOf } from './model';
import { Face, press, useMe, useTitle } from './people';
import { threadQuery } from './queries';
import { Settings } from './Settings';

const FACES = 6;

/** The open thread's head: its name (renamed in place), who is in it, and "⋯". */
export function ThreadHead({ id }: { id: string }) {
  const { data: t, isPending, error } = useQuery(threadQuery(id));
  const me = useMe();
  const title = useTitle(t) || (isPending ? '' : 'Thread');
  const [editing, setEditing] = useState(false);
  const [open, setOpen] = useState<'people' | 'add' | 'settings' | 'outline' | 'browse' | null>(null);
  const close = () => setOpen(null);
  const people = t ? othersOf(t, me) : [];
  const manage = t?.me?.can_manage !== false;
  const other = t && isDm(t) ? people[0] : undefined;
  const tasksOf = tasksAgentOf(t, me);
  const visibility = visibilityText(t);

  const more = (
    <PageMore>
      <MenuItem label="Rename" icon="edit" disabled={!manage} onSelect={() => setEditing(true)} />
      <MenuItem label="People" icon="people" onSelect={() => setOpen('people')} />
      <MenuItem label="Outline" icon="list" onSelect={() => setOpen('outline')} />
      <MenuItem label="Settings" icon="gear" onSelect={() => setOpen('settings')} />
      <MenuRule />
      <MenuItem label="Browse threads" icon="search" onSelect={() => setOpen('browse')} />
      <MenuItem label="Learned" icon="spark" onSelect={() => void press('learned.open', {})} />
    </PageMore>
  );

  return (
    <>
      <ItemHead
        page
        title={title}
        target={`thread:${id}`}
        lead={other ? <Face actor={other} /> : undefined}
        status={tasksOf && <StatusDots who={tasksOf} />}
        actions={
          t && (
            <>
              <ThreadCallHead thread={id} members={people} canPost={t.me?.can_post !== false} />
              {/* The server's archive clears a thread for every member: a manager's call on a team or named thread, never
                  on a DM or group DM (until a per-person archive exists). */}
              {manage && !isDm(t) && <IconButton icon="archive" label="Archive" onClick={() => press('threads.archive', { thread: id })} />}
            </>
          )
        }
        // nothing in the menu works on a thread that is gone
        more={chatGone(error) ? undefined : more}
        onRename={manage ? (next) => void press('threads.rename', { thread: id, title: next }) : undefined}
        renaming={editing}
        onRenamingChange={setEditing}
        renameLabel="Thread name"
      />
      {/* its place is kept while the thread is read, so the messages do not drop as it comes */}
      {(t || isPending) && (
        <div className="conv-about">
          <div className="ab-row">
            {people.length > 0 && (
              <button type="button" className="faces ab-people" aria-label="People" title="People" onClick={() => setOpen('people')}>
                {people.slice(0, FACES).map((a) => (
                  <Face key={a} actor={a} />
                ))}
                {people.length > FACES && <Count n={people.length - FACES} className="ab-n" label={`${people.length - FACES} more`} />}
              </button>
            )}
            {t?.task_id && <TaskChip task={String(t.task_id)} />}
            {visibility && <VisibilityChip label={visibility} tainted={Boolean(t?.personal_tainted)} />}
          </div>
        </div>
      )}
      {t && open === 'people' && <Members thread={t} onClose={close} onAdd={() => setOpen('add')} />}
      {t && open === 'add' && <AddPeople thread={t} have={new Set([...(me ? [me] : []), ...people])} onClose={close} />}
      {t && open === 'settings' && <Settings thread={t} onClose={close} />}
      {open === 'browse' && <Browse onClose={close} />}
      <Outline id={id} open={open === 'outline'} onOpenChange={(o) => setOpen(o ? 'outline' : null)} />
    </>
  );
}

/** The task the thread belongs to: its code and stage ("E604 Build"), from the task's own read. */
function TaskChip({ task }: { task: string }) {
  const { data, isPending } = useQuery(taskDetailQuery(task));
  if (isPending) return null;
  const code = data?.label || (data?.number != null ? `#${data.number}` : 'Task');
  return (
    <Link className="ab-chip" to="/task/$task" params={{ task }} data-target={`task:${task}`}>
      <Icon name="tasks" />
      <span>{code}</span>
      {data?.status === 'open' && data.stage?.name && <em>{data.stage.name}</em>}
    </Link>
  );
}
