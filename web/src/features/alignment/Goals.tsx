import { useRef, useState, type KeyboardEvent } from 'react';
import { announce } from '@/kit/Drag';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import type { TreeGoal } from '@/features/company/exports';
import { COLOUR_NAME, isColour, nextColour, stepGoal } from './model';
import { usePress } from './parts';

/* A list of goals as Alignment draws them, the company's and each teammate's alike: a dot that changes colour on a tap,
   a title that edits in place, "⋯" with Mark done, Archive and Auto, and `+ Add goal` at the end. A goal drags to a
   new place or a new owner; Alt+ArrowUp and Alt+ArrowDown move it on the keyboard. */

export interface GoalListProps {
  /** Who the goals belong to: `company` or the teammate's actor id. */
  owner: string;
  goals: readonly TreeGoal[];
  /** Each goal's element, for dragging. */
  drag: (el: HTMLElement | null) => void;
  /** May the viewer add a goal here. */
  mayAdd: boolean;
  /** The goal the address names: marked and brought into view. */
  selected?: string;
  addLabel?: string;
}

export function GoalList({ owner, goals, drag, mayAdd, selected, addLabel = 'Add goal' }: GoalListProps) {
  const order = goals.map((g) => g.id);
  return (
    <ul className="al-goals" data-owner={owner} aria-label="Goals">
      {goals.map((g) => (
        <GoalLine key={g.id} g={g} owner={owner} order={order} drag={drag} selected={g.id === selected} />
      ))}
      {mayAdd && <AddGoal owner={owner} label={addLabel} />}
    </ul>
  );
}

function GoalLine({ g, owner, order, drag, selected }: { g: TreeGoal; owner: string; order: readonly string[]; drag: (el: HTMLElement | null) => void; selected: boolean }) {
  const press = usePress();
  const [editing, setEditing] = useState(false);
  const kept = useRef(false);
  const mine = g.may_edit !== false;
  const colour = isColour(g.status) ? g.status : null;
  const save = (title: string) => {
    setEditing(false);
    if (kept.current) return void (kept.current = false);
    const t = title.trim();
    if (t && t !== g.title) void press('goals.update', { goal: g.id, title: t });
  };
  const keys = (e: KeyboardEvent<HTMLLIElement>) => {
    if (!mine || !e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') || (e.target as Element).closest('input')) return;
    e.preventDefault();
    const next = stepGoal(order, g.id, e.key === 'ArrowUp' ? -1 : 1);
    if (!next) return;
    void press('goals.move', { goal: g.id, owner, order: next });
    announce(`${g.title} moved to ${next.indexOf(g.id) + 1} of ${next.length}`);
  };
  return (
    <li
      ref={mine ? drag : undefined}
      className={selected ? 'al-goal is-selected' : 'al-goal'}
      data-goal={g.id}
      data-target={`goal:${g.id}`}
      onKeyDown={keys}
    >
      <button
        type="button"
        className="al-dot"
        data-c={colour ?? undefined}
        aria-label={`${colour ? COLOUR_NAME[colour] : 'No colour'}${mine ? `, make it ${COLOUR_NAME[nextColour(g.status)].toLowerCase()}` : ''}`}
        disabled={!mine}
        onClick={() => void press('goals.setColour', { goal: g.id, colour: nextColour(g.status) })}
      />
      {editing ? (
        <input
          className="al-edit"
          aria-label="Goal"
          defaultValue={g.title}
          maxLength={300}
          autoFocus
          onBlur={(e) => save(e.currentTarget.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') e.currentTarget.blur();
            if (e.key === 'Escape') {
              e.stopPropagation();
              kept.current = true;
              e.currentTarget.blur();
            }
          }}
        />
      ) : (
        <button type="button" className="al-title" disabled={!mine} title={g.title} onClick={() => setEditing(true)}>
          {g.title}
        </button>
      )}
      {mine && (
        <Menu trigger={<IconButton icon="more" label={`More for ${g.title}`} size="sm" quiet className="al-more" />}>
          <MenuItem label="Mark done" icon="check" onSelect={() => void press('goals.close', { goal: g.id, status: 'done' })} />
          {g.status_source === 'person' && <MenuItem label="Auto" icon="auto" onSelect={() => void press('goals.autoColour', { goal: g.id })} />}
          <MenuRule />
          <MenuItem label="Archive" icon="archive" onSelect={() => void press('goals.close', { goal: g.id, status: 'dropped' })} />
        </Menu>
      )}
    </li>
  );
}

function AddGoal({ owner, label }: { owner: string; label: string }) {
  const press = usePress();
  const [open, setOpen] = useState(false);
  const kept = useRef(false);
  if (!open)
    return (
      <li className="al-add">
        <button type="button" className="al-add-btn" onClick={() => setOpen(true)}>
          + {label}
        </button>
      </li>
    );
  const add = (title: string) => {
    setOpen(false);
    if (kept.current) return void (kept.current = false);
    const t = title.trim();
    if (t) void press('goals.create', { title: t, owner });
  };
  return (
    <li className="al-add">
      <input
        className="al-edit"
        aria-label="New goal"
        placeholder="New goal"
        maxLength={300}
        autoFocus
        onBlur={(e) => add(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') e.currentTarget.blur();
          if (e.key === 'Escape') {
            e.stopPropagation();
            kept.current = true;
            e.currentTarget.blur();
          }
        }}
      />
    </li>
  );
}
