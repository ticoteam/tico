// Company, Products and Risk. The only file other code imports from this feature.

export { CompanyPage, type CompanySearch } from './CompanyPage';
export { ProductsPage, type ProductsSearch } from './ProductsPage';
export { matterWhen, RiskPage, type RiskSearch, type RiskView } from './RiskPage';
export { LinksEntry, RuleLinks } from './RuleLinks';
export { floorQuery, goalNeedsQuery, goalsTreeQuery, productsQuery, risksQuery, riskQuery, type GoalColour, type GoalNeed, type TreeGoal } from './queries';
export { Face, NameOf } from './parts';
export {
  loadCompany,
  loadDisputes,
  loadProducts,
  loadRisk,
  loadRuleLinks,
  panelSearch,
  riskSearch,
} from './routing';

/** Where one goal opens: its row on Alignment, for a link from another page (a teammate's goals). */
export const goalLink = (goal: string) => ({ to: '/alignment', search: { goal }, href: `/alignment?goal=${encodeURIComponent(goal)}` }) as const;
