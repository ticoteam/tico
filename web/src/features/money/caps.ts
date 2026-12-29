import { useQuery } from '@tanstack/react-query';
import { meQuery } from '@/data';
import { useViewAs } from './parts';
import { accessQuery, type Access, type AccessTeammate } from './queries';
import type { FinanceTab } from './search';

/* Which Finance pages a viewer has, from their row on GET /api/v2/finance/access (ui/app/finance.ts finCapsOf and
   finTabShown). The server still refuses each read it does not allow; this only keeps the tab row to what opens. */

/** A view grant as the access list carries it (backend/finance/tab.py _grant_row). */
export type Grant = AccessTeammate['grants'][number];
export type Team = Access['teams'][number];
/** A teammate's row: their default, grants, rights, own budgets and whether the viewer may give them more. */
export type Mate = AccessTeammate;
/** The access list; `finance_approver` is who approves finance-admin actions, empty for the owner (owners only). */
export type AccessList = Access;

export type Caps = NonNullable<ReturnType<typeof capsOf>>;

/** What a teammate's Finance holds; null when they have no row. */
export function capsOf(acc: AccessList | null | undefined, who: string) {
  const row = acc?.teammates?.find((t) => t.teammate === who);
  if (!row) return null;
  const live = (row.grants ?? []).filter((g) => g.live && g.status === 'active');
  const what = new Set(live.map((g) => g.what));
  const owner = row.default === 'everything';
  const all = owner || what.has('everything');
  const rights = new Set(row.rights ?? []);
  const may = (right: string) => owner || rights.has(right) || rights.has('finance.admin');
  // Finance past one's own budgets: a default view, a grant, or finance.admin (backend/finance/handlers.py reads_budget).
  const sees = all || row.default !== 'none' || live.length > 0 || rights.has('finance.admin');
  const mine = !owner && (row.budgets ?? 0) > 0;
  const attribute = typeof row.attribute === 'boolean' ? row.attribute : owner || rights.has('finance.attribution') || rights.has('finance.admin');
  return {
    owner,
    all,
    rights,
    sees,
    mine,
    attribute,
    any: sees || mine || attribute,
    balance: all || what.has('balance_sheet') || what.has('bs_lines'),
    sources: all || what.has('sources'),
    budgets: owner || rights.has('finance.budgets') || rights.has('finance.admin'),
    payables: all || what.has('payables') || may('finance.ap'),
    receivables: all || what.has('receivables') || may('finance.ar'),
  };
}

/** Whether a tab opens for these caps. Tax is filed whole, so only a viewer who sees everything reads it. */
export function tabShown(tab: FinanceTab, caps: Caps, acc: AccessList | null | undefined, viewing: boolean): boolean {
  if (!caps.any) return false;
  if (tab === 'mine') return caps.mine;
  if (tab === 'attribution') return caps.attribute;
  if (!caps.sees) return false;
  switch (tab) {
    case 'balance':
      return caps.balance;
    case 'budgets':
      return caps.budgets;
    case 'sources':
      return caps.sources;
    case 'tax':
      return caps.all;
    case 'payables':
      return caps.payables;
    case 'receivables':
      return caps.receivables;
    case 'access':
      return !viewing && (!!acc?.can_view_as || caps.rights.has('finance.admin') || (acc?.teammates?.length ?? 0) > 1);
    default:
      return true;
  }
}

/** The viewer's caps (the teammate's, while the owner reads as one). Until the list says, every tab shows and each
    read's own answer decides (a refusal is the page's no-access state). `pending`: no answer yet, not even a failed one.
    A page that mounts reads a failed list again: were that pending too, the page would leave and come back for ever. */
export function useCaps() {
  const meRead = useQuery(meQuery);
  const me = meRead.data?.id;
  const q = useQuery(accessQuery);
  const acc = q.data as AccessList | null | undefined;
  const as = useViewAs();
  const who = as && acc?.can_view_as ? as : me;
  const caps = who ? capsOf(acc, who) : null;
  const viewing = !!as && who !== me;
  return { acc, me, caps, pending: !q.isFetched || meRead.isPending, shown: (tab: FinanceTab) => !caps || tabShown(tab, caps, acc, viewing) };
}
