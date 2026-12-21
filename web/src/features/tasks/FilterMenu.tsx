import { useQuery } from '@tanstack/react-query';
import { useAction } from '@/actions';
import { meQuery, useIdentities } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { IconButton } from '@/kit/IconButton';
import { MenuItem, MenuRule, MenuSub, Menu } from '@/kit/Menu';
import { isFiltered, tagsQuery, type Due, type Filters, type Sort } from './queries';

/** Due's choices, as the menu and the chip say them (backend/task_match.py DUE). */
export const DUE_NAMES: Record<Due, string> = { overdue: 'Overdue', week: 'Due this week', any: 'Has a due date' };

type Who = 'owner' | 'waiting' | 'asked';

/**
 * Filter: For you, then Owner ›, Waiting on ›, Asked by ›, Tag ›, Due › (list.js filterMenu). Each choice is
 * `tasks.filter`, so it lands in the address.
 */
export function FilterMenu({ phone, filters }: { filters: Filters; phone?: boolean }) {
  return (
    <Menu
      searchable={false}
      trigger={
        <IconButton icon="filter" label="Filter" on={isFiltered({ ...filters, q: undefined })} data-target="tasks:filter" data-phone={phone || undefined} />
      }
    >
      <FilterItems filters={filters} />
    </Menu>
  );
}

/** The filter's rows, for a menu of their own or, on a phone, a page "⋯"'s Filter ›. */
export function FilterItems({ filters }: { filters: Filters }) {
  const filter = useAction('tasks.filter');
  const actors = useIdentities()?.actors ?? [];
  const tags = useQuery(tagsQuery).data ?? [];
  const me = useQuery(meQuery).data?.id;
  const mine = !!me && filters.waiting === me;
  const people = (key: Who, label: string) => (
    <MenuSub label={label}>
      {actors.map((a) => (
        <MenuItem
          key={a.id}
          label={a.name}
          lead={<Avatar kind={a.kind} name={a.name} hue={a.hue} decorative />}
          on={filters[key] === a.id}
          onSelect={() => void filter.run({ [key]: filters[key] === a.id ? null : a.id })}
        />
      ))}
    </MenuSub>
  );
  return (
    <>
      {/* For you: the tasks whose turn is yours (Waiting on you) */}
      {me && (
        <>
          <MenuItem label="For you" on={mine} onSelect={() => void filter.run({ waiting: mine ? null : me })} />
          <MenuRule />
        </>
      )}
      {people('owner', 'Owner')}
      {people('waiting', 'Waiting on')}
      {people('asked', 'Asked by')}
      {tags.length > 0 && (
        <MenuSub label="Tag">
          {tags.map(({ key }) => (
            <MenuItem key={key} label={key} on={filters.tag === key} onSelect={() => void filter.run({ tag: filters.tag === key ? null : key })} />
          ))}
        </MenuSub>
      )}
      <MenuSub label="Due">
        {(Object.keys(DUE_NAMES) as Due[]).map((d) => (
          <MenuItem key={d} label={DUE_NAMES[d]} on={filters.due === d} onSelect={() => void filter.run({ due: filters.due === d ? null : d })} />
        ))}
      </MenuSub>
    </>
  );
}

/** Sort's choices, as the menu says them: the board's order (the default), Priority, then by when each task was made. */
export const SORT_NAMES: Record<Sort, string> = { board: 'Board order', priority: 'Priority', newest: 'Newest', oldest: 'Oldest' };

/** Sort's rows (the list beside an open task, its tools' Sort ›). Each choice is `tasks.sort`, kept in the list's search. */
export function SortItems({ sort }: { sort: Sort | undefined }) {
  const order = useAction('tasks.sort');
  return (
    <>
      {(Object.keys(SORT_NAMES) as Sort[]).map((s) => (
        <MenuItem key={s} label={SORT_NAMES[s]} on={(sort ?? 'board') === s} onSelect={() => void order.run({ sort: s })} />
      ))}
    </>
  );
}
