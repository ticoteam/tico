import type { QueryClient } from '@tanstack/react-query';
import { directoryQuery, firstRead, inTime } from '@/data';
import { budgetDay, monthSpan, pnlRange } from './model';
import { accessQuery, budgetsQuery, inboxQuery, pnlQuery, sourcesQuery } from './queries';
import type { FinanceSearch } from './search';

/* What each page reads first, before it draws. Finance's pages draw their own states (a refusal there keeps the
   view-as Stop), so its reads are only warmed. */

export function loadFinance(qc: QueryClient, search: FinanceSearch): Promise<unknown> {
  // which tabs there are, and their counts: read with the page, so no tab comes, goes or widens under the pointer;
  // and who everyone is, so no id's words stand where a name comes
  const head = inTime(Promise.all([firstRead(qc, accessQuery), firstRead(qc, inboxQuery(search.as)), firstRead(qc, directoryQuery)]), 1500);
  const ym = budgetDay().slice(0, 7);
  const as = search.as;
  const month = pnlQuery({ ...monthSpan(ym), period: 'month', basis: 'accrual' }, as);
  if (!search.tab) {
    // Access picks the landing tab; warm the default P&L range at the same time.
    const period = search.period ?? 'month';
    const r = pnlRange(period, search.from);
    void qc.prefetchQuery(pnlQuery({ start: r.start, end: r.end, period, basis: search.basis ?? 'accrual' }, as));
    return head;
  }
  const reads: Promise<unknown>[] = [head];
  if (search.tab === 'sources') reads.push(qc.ensureQueryData(sourcesQuery(as)));
  if (search.tab === 'budgets') reads.push(qc.ensureQueryData(budgetsQuery(budgetDay(), as)), qc.ensureQueryData(month));
  if (search.tab === 'pnl') {
    const period = search.period ?? 'month';
    const r = pnlRange(period, search.from);
    reads.push(qc.ensureQueryData(pnlQuery({ start: r.start, end: r.end, period, basis: search.basis ?? 'accrual' }, as)));
  }
  return Promise.all(reads).catch(() => undefined);
}
