import type { ReactNode } from 'react';
import { NeedsYouRows } from './NeedsYouPage';

/** For you as a pill draws it: the list itself, drawn as it is (Tasks' For you, a pipeline's For you with `pipeline`,
    `none` when it has no rows there). A task opened from it opens with Needs you as its list (`data-list`,
    router.tsx), so an answer that leaves nothing on it opens the next row. `sorting`: Tico is sorting it (its rows
    past the top few wait). */
export function NeedsYouList({ sorting, pipeline, none }: { sorting: boolean; pipeline?: string; none?: ReactNode }) {
  return (
    <div className="ny-list" data-list="">
      <NeedsYouRows sorting={sorting} bare pipeline={pipeline} none={none} />
    </div>
  );
}
