import { useId, type ReactNode } from 'react';
import { FoldButton } from '@/kit/SectionHead';
import { Skeleton } from '@/kit/Skeleton';
import { Page, PanelSlot } from '@/pagekinds/_parts';
import { fmtCount, fmtShortCount } from '@/lib';
import type { PageBaseProps, PageTab } from '@/pagekinds/types';

export interface BoardProps extends PageBaseProps {
  /** The row of pills under the head (a pipeline's All, stages, Snoozed, Done, Closed). */
  tabs?: readonly PageTab[];
  /** The filter row (`<FilterRow>`), while a filter is set. */
  filter?: ReactNode;
  /** One `<BoardColumn>` per stage, in order. */
  columns: ReactNode;
  /** How many columns it will have, when that is known while its tasks are read. */
  stages?: number;
  /** Empty or folded stages, as strips at the right (`<BoardColumn folded>`). */
  folded?: ReactNode;
  /** A side panel beside the board (`<SidePanel>`), as List has. */
  panel?: ReactNode;
}

/** The same rows as cards in columns, one per stage, scrolling sideways. Only a pipeline has a board. */
export function Board({ filter, columns, stages, folded, panel, ...page }: BoardProps) {
  return (
    <Page kind="board" under={filter} over={panel && <PanelSlot>{panel}</PanelSlot>} skeleton={<BoardSkeleton stages={stages} />} {...page}>
      <div className="page-body board-wrap pk-body-board">
        <div className="board" data-scroll role="region" aria-label="Stages">
          <div className="board-in">
            {columns}
            {folded}
          </div>
        </div>
      </div>
    </Page>
  );
}

export interface BoardColumnProps {
  /** The stage's name. */
  name: string;
  count?: number;
  /** How many of its tasks wait on you: the Flow mark and the number at the head's right. */
  waits?: ReactNode;
  /** A strip the height of the board, its name written down it. */
  folded?: boolean;
  /** Makes the name the fold control. */
  onToggle?: () => void;
  target?: string;
  /** "12 more", under the cards a column shows. */
  more?: ReactNode;
  /** The head's "⋯", at its right edge. */
  menu?: ReactNode;
  /** In the name's place while it is being edited (Rename). */
  editing?: ReactNode;
  /** The cards. */
  children?: ReactNode;
  /** More classes on the column (a quiet one: an empty stage, a pipeline's Done). */
  className?: string;
}

/** One stage of a board: its name (the fold control), count and waits, then its cards. */
export function BoardColumn({ name, count, waits, folded = false, onToggle, target, more, menu, editing, children, className }: BoardColumnProps) {
  const id = useId();
  return (
    <section className={['col', folded && 'is-fold', className].filter(Boolean).join(' ')} aria-label={name} data-target={target}>
      <header className="col-head">
        <h2 className="sec-name">
          {editing ?? (onToggle ? (
            <FoldButton name={name} count={count} short={folded} open={!folded} onToggle={onToggle} controls={id} />
          ) : (
            <>
              {name}
              {count !== undefined && <span className="stage-n">{folded ? fmtShortCount(count) : fmtCount(count)}</span>}
            </>
          ))}
        </h2>
        {!folded && <span className="col-gap" aria-hidden="true" />}
        {waits}
        {menu}
      </header>
      {!folded && (
        <div id={id} className="col-cards">
          {children}
          {more}
        </div>
      )}
    </section>
  );
}

const SK = [
  [35, [[86, 54], [72], [90, 40]]],
  [24, [[78, 62], [88], [64, 48], [92, 30]]],
  [32, [[82], [70, 56]]],
] as const;

/** Even columns of card-shaped bars (list.js, board loading): one per stage, three when the stages are not known. */
export function BoardSkeleton({ stages }: { stages?: number }) {
  const cols = Array.from({ length: stages || SK.length }, (_, i) => SK[i % SK.length]!);
  return (
    <div className="page-body board-wrap pk-body-board">
      <div className="board is-loading">
        <div className="board-in">
          {cols.map(([head, cards], i) => (
            <section key={i} className="col" aria-hidden="true">
              <header className="col-head">
                <Skeleton className="sk-head" width={head} />
              </header>
              <div className="col-cards">
                {cards.map((lines, j) => (
                  <div key={j} className="card is-skeleton">
                    {lines.map((w, k) => (
                      <Skeleton key={k} width={w} />
                    ))}
                    <div className="card-foot">
                      <Skeleton className="sk-av" />
                    </div>
                  </div>
                ))}
              </div>
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}
