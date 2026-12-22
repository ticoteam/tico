import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { announce } from '@/kit/Drag';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { isComposing } from '@/lib/keyboard';
import type { TreeGoal } from '@/features/company/exports';
import { COLOUR_NAME, isColour, nextColour, stepGoal, type MoveTarget } from './model';
import { usePress } from './parts';
import { useKeyboardHold } from '@/kit/KeyboardHold';

/* A list of goals as Alignment draws them, the company's and each teammate's alike: a dot that changes colour on a tap,
   a title that edits in place, "⋯" with Mark done, Move to, Archive and Auto, and `+ Add goal` at the end (a quiet `+`
   on a chart row). A goal
   drags to a new place, or to a new owner when the viewer may hand it on; Alt+ArrowUp and Alt+ArrowDown move it on the
   keyboard, and Move to hands it on from the keyboard or a phone. */

export interface GoalListProps {
  /** Who the goals belong to: `company` or the teammate's actor id. */
  owner: string;
  goals: readonly TreeGoal[];
  /** Each goal's element, for dragging. */
  drag: (el: HTMLElement | null) => void;
  /** May the viewer add a goal here and put these goals in order: the list takes drops only then. */
  mayAdd: boolean;
  /** The goal the address names: marked and brought into view. */
  selected?: string;
  addLabel?: string;
  /** The lists a goal the viewer may hand on can go to (Move to), this one left out. */
  targets?: readonly MoveTarget[];
  /** A chart row's list, named for its owner: a quiet `+` stands for Add goal, on its own line only while the list is
      empty and otherwise tucked beside the last goal, shown on hover or focus. */
  quietAdd?: string;
}

export function GoalList({ owner, goals, drag, mayAdd, selected, addLabel = 'Add goal', targets = [], quietAdd }: GoalListProps) {
  const order = goals.map((g) => g.id);
  const elsewhere = targets.filter((t) => t.owner !== owner);
  return (
    <ul className="al-goals" data-owner={owner} data-arrange={mayAdd ? '' : undefined} aria-label="Goals">
      {goals.map((g) => (
        <GoalLine key={g.id} g={g} owner={owner} order={order} arrange={mayAdd} targets={elsewhere} drag={drag} selected={g.id === selected} />
      ))}
      {mayAdd && <AddGoal owner={owner} label={addLabel} quiet={quietAdd} tucked={quietAdd !== undefined && goals.length > 0} />}
    </ul>
  );
}

interface GoalLineProps {
  g: TreeGoal;
  owner: string;
  order: readonly string[];
  /** May the viewer put this list in order. */
  arrange: boolean;
  targets: readonly MoveTarget[];
  drag: (el: HTMLElement | null) => void;
  selected: boolean;
}

function GoalLine({ g, owner, order, arrange, targets, drag, selected }: GoalLineProps) {
  const press = usePress();
  const [editing, setEditing] = useState(false);
  const kept = useRef(false);
  const { hold, release } = useKeyboardHold();
  // Enter or Escape hands the focus back to the title; Tab out of the box goes on as usual.
  const back = useRef(false);
  const title = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (editing || !back.current) return;
    back.current = false;
    title.current?.focus();
  }, [editing]);
  const mine = g.may_edit !== false;
  const movable = mine && !!g.may_move;
  const colour = isColour(g.status) ? g.status : null;
  const save = (text: string) => {
    setEditing(false);
    if (kept.current) return void (kept.current = false);
    const t = text.trim();
    if (t && t !== g.title) void press('goals.update', { goal: g.id, title: t });
  };
  const moveTo = (t: MoveTarget) => {
    void press('goals.move', { goal: g.id, owner: t.owner, order: [...t.order.filter((id) => id !== g.id), g.id] });
    announce(`${g.title} moved to ${t.name}`);
  };
  const keys = (e: KeyboardEvent<HTMLLIElement>) => {
    if (!mine || !arrange || !e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') || (e.target as Element).closest('input')) return;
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
      data-move={movable ? '' : undefined}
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
          onFocus={release}
          onBlur={(e) => {
            const v = e.currentTarget.value;
            if (!hold(() => save(v))) save(v);
          }}
          onKeyDown={(e) => {
            if (isComposing(e)) return;
            if (e.key === 'Enter') {
              back.current = true;
              e.currentTarget.blur();
            }
            if (e.key === 'Escape') {
              e.stopPropagation();
              kept.current = true;
              back.current = true;
              e.currentTarget.blur();
            }
          }}
        />
      ) : (
        <button ref={title} type="button" className="al-title" disabled={!mine} title={g.title} onClick={() => setEditing(true)}>
          {g.title}
        </button>
      )}
      {mine && (
        <Menu trigger={<IconButton icon="more" label={`More for ${g.title}`} size="sm" quiet className="al-more" />}>
          <MenuItem label="Mark done" icon="check" onSelect={() => void press('goals.close', { goal: g.id, status: 'done' })} />
          {g.status_source === 'person' && <MenuItem label="Auto" icon="auto" onSelect={() => void press('goals.autoColour', { goal: g.id })} />}
          {movable && targets.length > 0 && (
            <MenuSub label="Move to" icon="arrow">
              {targets.map((t) => (
                <MenuItem key={t.owner} label={t.name} onSelect={() => moveTo(t)} />
              ))}
            </MenuSub>
          )}
          <MenuRule />
          <MenuItem label="Archive" icon="archive" onSelect={() => void press('goals.close', { goal: g.id, status: 'dropped' })} />
        </Menu>
      )}
    </li>
  );
}

function AddGoal({ owner, label, quiet, tucked }: { owner: string; label: string; quiet?: string; tucked: boolean }) {
  const press = usePress();
  const [open, setOpen] = useState(false);
  const kept = useRef(false);
  const { hold, release } = useKeyboardHold();
  if (!open && quiet !== undefined)
    return (
      <li className={tucked ? 'al-add is-tucked' : 'al-add'}>
        <button type="button" className="al-add-quiet" aria-label={`Add goal for ${quiet}`} title="Add goal" onClick={() => setOpen(true)}>
          <Icon name="plus" />
          <span className="al-add-word">Goal</span>
        </button>
      </li>
    );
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
        onFocus={release}
        onBlur={(e) => {
          const v = e.currentTarget.value;
          if (!hold(() => add(v))) add(v);
        }}
        onKeyDown={(e) => {
          if (isComposing(e)) return;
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
