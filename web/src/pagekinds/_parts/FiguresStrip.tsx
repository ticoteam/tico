import type { Figure } from '@/pagekinds/types';

export interface FiguresStripProps {
  figures: readonly Figure[];
  /** Names the strip for a screen reader. */
  label?: string;
}

/**
 * The one row of figures (aaa-audit-a, KPI strip): across the full width with a rule between them and a sparkline each
 * (pages/3-company/finance.js `widgets`). Two by two only in a narrow column (the agent's 360) and on a phone. Every
 * tile draws all three lines, as the mock does, so a missing value or sub keeps its line and the tiles' words share
 * baselines; the sparkline keeps to the bottom right.
 */
export function FiguresStrip({ figures, label = 'Figures' }: FiguresStripProps) {
  return (
    <div className="widgets pk-figs" role="group" aria-label={label}>
      {figures.map((f) => {
        const body = (
          <>
            <span className="widget-main">
              <span className="widget-title">{f.label}</span>
              <b>{f.value}</b>
              <span className="widget-sub">{f.sub}</span>
            </span>
            {f.spark}
          </>
        );
        // a figure that opens its own detail (a KPI beside Growth) is one press
        return f.open ? (
          <button key={f.label} type="button" className="widget is-open" data-target={f.target} onClick={f.open}>
            {body}
          </button>
        ) : (
          <div key={f.label} className="widget" data-target={f.target}>
            {body}
          </div>
        );
      })}
    </div>
  );
}
