import { Suspense } from 'react';
import { lazyRetry } from '@/kit/lazyRetry';
import { List } from '@/pagekinds';
import { useBooksReturn } from './booksReturn';
import { useCaps } from './caps';
import { useFinanceHead } from './head';
import { FINANCE_TAB_IDS, type FinanceSearch, type FinanceTab } from './search';

const AccessPage = lazyRetry(() => import('./Access').then((m) => ({ default: m.AccessPage })));
const BooksPage = lazyRetry(() => import('./Books').then((m) => ({ default: m.BooksPage })));
const BudgetsPage = lazyRetry(() => import('./Budgets').then((m) => ({ default: m.BudgetsPage })));
const PnlPage = lazyRetry(() => import('./Pnl').then((m) => ({ default: m.PnlPage })));
const SourcesPage = lazyRetry(() => import('./Sources').then((m) => ({ default: m.SourcesPage })));

/** Finance: its pages under one title, the tab in `?tab=`, each only for a viewer who may open it (finTabShown). A
    page outside the viewer's rights says so; the plain address lands directly on P&L, or the first page they have. */
export function FinancePage({ search }: { search: FinanceSearch }) {
  const [failure, dismiss] = useBooksReturn(search);
  const { shown, pending, caps } = useCaps();
  // The plain address waits for the access list, so a teammate who has only My budget lands there, not on P&L.
  if (!search.tab && pending) return <Waiting />;
  const tab: FinanceTab = search.tab ?? (shown('pnl') ? 'pnl' : (FINANCE_TAB_IDS.find(shown) ?? 'pnl'));
  // My budget is a tab only for a teammate who sees nothing else, but whoever reads every budget (the owner) may open it
  if (!shown(tab) && !(tab === 'mine' && caps?.budgets)) return <Closed active={tab} />;
  let page;
  if (tab === 'pnl') page = <PnlPage search={search} />;
  else if (tab === 'budgets' || tab === 'mine') page = <BudgetsPage search={search} mine={tab === 'mine'} />;
  else if (tab === 'sources') page = <SourcesPage failure={failure} onDismiss={dismiss} search={search} />;
  else if (tab === 'access') page = <AccessPage search={search} />;
  else page = <BooksPage tab={tab} />;
  return <Suspense fallback={<Waiting active={tab} />}>{page}</Suspense>;
}

/** A page this viewer may not open: no access, without Try again. */
function Closed({ active }: { active?: FinanceTab }) {
  const head = useFinanceHead(active);
  return <List {...head} state="no-access" sections={null} />;
}

function Waiting({ active }: { active?: FinanceTab }) {
  const head = useFinanceHead(active);
  return <List {...head} state="loading" sections={null} />;
}
