import type { HTMLAttributes, ReactElement, ReactNode, Ref } from 'react';
import { useAction } from '@/actions';
import { useActorIdentity, useWorking } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { waitsOnMe } from './needs';
import type { Stage, TaskItem } from './queries';

/** A teammate's face from the directory; nothing for nobody. Its ring is `live` where the caller knows it (a task's own
    card: working on that task now), else the teammate working at all. */
export function Face({ actor, size = 22, live }: { actor: string | null | undefined; size?: 22 | 28; live?: boolean }) {
  const who = useActorIdentity(actor);
  const working = useWorking(actor ?? '');
  if (!actor) return null;
  return <Avatar kind={who?.kind ?? (actor.startsWith('bot:') ? 'agent' : 'person')} name={who?.name ?? (actor.startsWith('bot:') ? 'Agent' : 'Person')} hue={who?.hue} live={live ?? working} size={size} />;
}

/** Who a task's card shows: its owner (often the stage's agent), and beside it the person it is assigned to when that is
    someone else, so a ticket the QA Owner holds for you still shows your face. */
export function Faces({ t, live }: { t: Pick<TaskItem, 'owner_id' | 'assignee_id'>; live?: boolean }) {
  const person = t.assignee_id?.startsWith('human:') && t.assignee_id !== t.owner_id ? t.assignee_id : null;
  if (!person) return <Face actor={t.owner_id} live={live} />;
  return (
    <span className="card-faces">
      <Face actor={t.owner_id} live={live} />
      <Face actor={person} live={false} />
    </span>
  );
}

/** An agent is on the task now (starting or working): the ring on its owner's face says so. Queued shows nothing. */
export const workingOn = (t: Pick<TaskItem, 'status_line'>) => t.status_line === 'working' || t.status_line === 'starting';

/** What hangs in a row's margin: the amber Flow mark when it waits on you (Needs you names it), else nothing. A
    stopped agent, someone else's turn and work going on show inside the task. */
export function markOf(t: Pick<TaskItem, 'id'>, needs: ReadonlySet<string> | undefined): ReactNode {
  return waitsOnMe(t, needs) ? <FlowMark /> : null;
}

/** The ladder brought the task to a person: stopped. */
export const StoppedMark = () => (
  <span className="stuck" title="Stopped">
    <Icon name="pause" />
  </span>
);

export { waitsOnMe } from './needs';

/** The address a task row opens: the task inside its pipeline. */
export const taskHref = (pipeline: string, t: Pick<TaskItem, 'id' | 'number'>) =>
  `/tasks/${encodeURIComponent(pipeline)}/${t.number ?? encodeURIComponent(t.id)}`;

/** A pending row (filed, not yet answered) is not a link and has no menu. */
export const isPending = (t: Pick<TaskItem, 'id'>) => t.id.startsWith('tmp:');

/**
 * A row or a card with its "Move to" menu: on "⋯" (a pointer or the keyboard) and on a right click or a long press.
 * The move is an action, so Tico moves a task the same way.
 */
export function Movable({
  off,
  task,
  stages,
  wrap,
  after,
  children,
}: {
  task: TaskItem;
  stages: readonly Stage[];
  off?: boolean;
  /** The wrapper's own props: a card's drag. */
  wrap?: HTMLAttributes<HTMLDivElement> & { 'data-task'?: string; ref?: Ref<HTMLDivElement> };
  /** Beside the card, after its menu: a link of its own (Paused's Fix). */
  after?: ReactNode;
  children: ReactElement;
}) {
  const move = useAction('tasks.move');
  if (off || isPending(task)) return <div className="tk-item">{children}</div>;
  const items = stages.map((s) => (
    <MenuItem key={s.id} label={s.name} on={s.id === task.stage_id} onSelect={() => s.id !== task.stage_id && void move.run({ task: task.id, to: s.id })} />
  ));
  return (
    <div className="tk-item" {...wrap}>
      <ContextMenu items={items}>{children}</ContextMenu>
      <Menu trigger={<IconButton icon="more" label="Move to" size="sm" className="tk-more" />}>{items}</Menu>
      {after}
    </div>
  );
}

/** How many of the tasks it holds up a Blocks pill names; past them, "+N". */
const BLOCKS_SHOWN = 2;

/** "Blocks E613, E633": the open tasks this one holds up, by their label (or number). Past two, "Blocks E1, E2 +10",
    every one in its tooltip, so a task that holds up many never crowds its title out of a row or a card. */
export function Blocks({ t }: { t: { blocks?: readonly { label?: string | null; number: number | null }[] } }) {
  const names = (t.blocks ?? []).map((b) => b.label ?? (b.number != null ? `#${b.number}` : null)).filter(Boolean);
  if (!names.length) return null;
  const more = names.length - BLOCKS_SHOWN;
  if (more <= 0) return <Pill>Blocks {names.join(', ')}</Pill>;
  return <Pill title={`Blocks ${names.join(', ')}`}>Blocks {names.slice(0, BLOCKS_SHOWN).join(', ')} +{more}</Pill>;
}
