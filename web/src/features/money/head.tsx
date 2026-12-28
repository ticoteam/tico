import { useQuery } from '@tanstack/react-query';
import { useActorIdentity } from '@/data';
import { idWords } from '@/lib/actors';
import type { PageBaseProps, PageTab } from '@/pagekinds';
import { useCaps } from './caps';
import { ActLink, useViewAs } from './parts';
import { inboxQuery } from './queries';
import { FINANCE_TABS, type FinanceTab } from './search';
import './money.css';

export const FIN = '/company/finance';

/** Where each kind of finance waiting item is handled, so its count badges the matching tab. */
export const KIND_TAB: Record<string, FinanceTab> = {
  uncategorized: 'transactions',
  unmatched_receipt: 'transactions',
  missing_receipt: 'transactions',
  unreconciled: 'transactions',
  bill_to_enter: 'payables',
  bill_due: 'payables',
  bill_email: 'payables',
  invoice_overdue: 'receivables',
  budget_near_limit: 'budgets',
  sync_failed: 'sources',
  period_ready: 'balance',
};

/** Finance's tab row: P&L is the plain landing address and each other tab carries `?tab=`. */
const FINANCE_PAGE_TABS: readonly PageTab[] = FINANCE_TABS.map(([id, label]) => ({
  label,
  to: FIN,
  target: `tab:${id}`,
  ...(id === 'pnl' ? {} : { search: { tab: id } }),
}));

/** What every Finance page shares: its name, its address, its tabs and the class the page's own CSS hangs on. */
export const financeHead = { title: 'Finance', path: FIN, className: 'money', tabs: FINANCE_PAGE_TABS } satisfies Partial<PageBaseProps> & {
  tabs: readonly PageTab[];
};

/** The head, and while the owner reads Finance as a teammate, whose view it is (with Stop) and tabs that keep it. The
    tabs are the pages the viewer (or the teammate read as) may open (finTabShown), with wait counts on matching tabs. */
export function useFinanceHead(active?: FinanceTab) {
  const as = useViewAs();
  const who = useActorIdentity(as ?? null);
  const { shown, caps, pending } = useCaps();
  const inbox = useQuery({ ...inboxQuery(as), enabled: !!caps?.sees });
  const counts = new Map<FinanceTab, number>();
  for (const [kind, n] of Object.entries(inbox.data?.counts ?? {})) {
    const dest = KIND_TAB[kind];
    if (dest) counts.set(dest, (counts.get(dest) ?? 0) + n);
  }
  const tabs: PageTab[] = [];
  FINANCE_TABS.forEach(([id], i) => {
    // My budget is the one tab most viewers do not have: it waits for the access list, so it never shows and goes.
    if (!shown(id) || (pending && id === 'mine' && id !== active)) return;
    const base = FINANCE_PAGE_TABS[i]!;
    const count = counts.get(id);
    const on = active ? id === active : undefined;
    tabs.push({
      ...base,
      ...(as ? { search: { ...base.search, as } } : {}),
      ...(count ? { count } : {}),
      ...(on !== undefined ? { on } : {}),
    });
  });
  if (!as) return { ...financeHead, tabs };
  const name = who?.name ?? idWords(as);
  const stop = (
    <ActLink to={FIN} search={{ as: undefined }} action="finance.viewAs" input={{}}>
      Stop
    </ActLink>
  );
  return {
    ...financeHead,
    tabs,
    sub: (
      <span className="view-as" role="status">
        {`Viewing as ${name}`}
        {stop}
      </span>
    ),
    // A page closed to the teammate draws no head: Stop stays reachable from the no-access state itself.
    noAccess: { text: `Viewing as ${name}`, actions: stop },
  };
}

export const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`;
