import { useNavigate } from '@tanstack/react-router';
import { useAction } from '@/actions';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { ValueButton } from '@/kit/ValueButton';
import type { Pipeline } from './queries';
import { ALL_TASKS } from './search';

// In the first load, through the loading page (Pending.tsx): nothing here may bring the Tasks page or its styles.
/** The head's pick: All tasks, then every pipeline. `current` is the open pipeline's id, or All tasks' own word. */
export function PipelinePick({ pipelines, current }: { pipelines: readonly Pipeline[]; current: string }) {
  const open = useAction('tasks.open');
  const navigate = useNavigate();
  // blank, not another name, until the pipelines are read
  const name = current === ALL_TASKS ? 'All tasks' : (pipelines.find((x) => x.id === current)?.name ?? (current && pipelines.length ? 'Tasks' : '\u00a0'));
  return (
    <Menu
      align="start"
      trigger={
        <ValueButton look="scope" data-target="tasks:pipeline">
          {name}
        </ValueButton>
      }
    >
      <MenuItem label="All tasks" on={current === ALL_TASKS} onSelect={() => void navigate({ to: '/tasks/all' })} />
      <MenuRule />
      {pipelines.map((x) => (
        <MenuItem key={x.id} label={x.name} on={x.id === current} onSelect={() => void open.run({ pipeline: x.id })} />
      ))}
    </Menu>
  );
}
