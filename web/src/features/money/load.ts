import type { QueryClient } from '@tanstack/react-query';
import { budgetDay, monthSpan, pnlRange } from './model';
import { accessQuery, budgetsQuery, pnlQuery, sourcesQuery } from './queries';
import type { FinanceSearch } from './search';

/* What each page reads first, before it draws. Finance's pages draw their own states (a refusal there keeps the
   view-as Stop), so its reads are only warmed. */

export function loadFinance(qc: QueryClient, search: FinanceSearch): Promise<unknown> | undefined {
  void qc.prefetchQuery(accessQuery);
  const ym = budgetDay().slice(0, 7);
  const as = search.as;
  const month = pnlQuery({ ...monthSpan(ym), period: 'month', basis: 'accrual' }, as);
  if (!search.tab) {
    // Access picks the landing tab; warm the default P&L range at the same time.
    const period = search.period ?? 'month';
    const r = pnlRange(period, search.from);
    void qc.prefetchQuery(pnlQuery({ start: r.start, end: r.end, period, basis: search.basis ?? 'accrual' }, as));
    return;
  }
  const reads: Promise<unknown>[] = [];
  if (search.tab === 'sources') reads.push(qc.ensureQueryData(sourcesQuery(as)));
  if (search.tab === 'budgets') reads.push(qc.ensureQueryData(budgetsQuery(budgetDay(), as)), qc.ensureQueryData(month));
  if (search.tab === 'pnl') {
    const period = search.period ?? 'month';
    const r = pnlRange(period, search.from);
    reads.push(qc.ensureQueryData(pnlQuery({ start: r.start, end: r.end, period, basis: search.basis ?? 'accrual' }, as)));
  }
  return Promise.all(reads).catch(() => undefined);
}
