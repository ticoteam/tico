import { describe, expect, it } from 'vitest';
import type { TaskData } from './queries';
import { peopleOn } from './TaskHead';

/* Made-up people only. */
type On = Parameters<typeof peopleOn>[0];
const turn = (state: string, who: string) => ({ state, who }) as unknown as TaskData['turn'];

describe('who the task head shows on it', () => {
  it('shows each teammate once, in the order of their first role, with all their roles', () => {
    const t: On = { requester_id: 'human:ana', owner_id: 'bot:qa', assignee_id: 'human:ana', turn: turn('person', 'human:ben') };
    expect(peopleOn(t)).toEqual([
      { id: 'human:ana', roles: ['Requester', 'Assignee'] },
      { id: 'bot:qa', roles: ['Owner'] },
      { id: 'human:ben', roles: ['Waiting on'] },
    ]);
  });

  it('adds no face for a wait on a task or a snooze, nor for a role nobody holds', () => {
    const t: On = { requester_id: 'human:ana', owner_id: null, assignee_id: 'keeper', turn: turn('task', 'task-7') };
    expect(peopleOn(t)).toEqual([{ id: 'human:ana', roles: ['Requester'] }]);
    expect(peopleOn({ ...t, turn: turn('snoozed', 'human:ana') })).toEqual([{ id: 'human:ana', roles: ['Requester'] }]);
  });
});
