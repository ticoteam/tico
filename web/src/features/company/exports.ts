// Company, Strategy (and Brand), Market, Products and Risk. The only file other code imports from this feature.

export { CompanyPage, type CompanySearch } from './CompanyPage';
export { BrandPage, STRATEGY_TABS, strategyHead, StrategyRead, strategyTabs, useNoStrategy, type StrategySearch, type StrategyTab } from './StrategyPage';
export { MarketPage } from './MarketPage';
export { ProductsPage, type ProductsSearch } from './ProductsPage';
export { matterWhen, RiskPage, type RiskSearch, type RiskView } from './RiskPage';
export { LinksEntry, RuleLinks } from './RuleLinks';
export { floorQuery, goalNeedsQuery, goalsTreeQuery, productsQuery, risksQuery, riskQuery, strategyQuery, type GoalColour, type GoalNeed, type TreeGoal } from './queries';
export { amount, Face, NameOf } from './parts';
export {
  loadCompany,
  loadDisputes,
  loadMarket,
  loadProducts,
  loadRisk,
  loadRuleLinks,
  loadStrategy,
  marketSearch,
  panelSearch,
  riskSearch,
  strategySearch,
} from './routing';

/** Where one goal opens: its row on Alignment, for a link from another page (a teammate's goals). */
export const goalLink = (goal: string) => ({ to: '/alignment', search: { goal }, href: `/alignment?goal=${encodeURIComponent(goal)}` }) as const;
