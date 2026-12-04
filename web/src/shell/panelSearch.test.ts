import { describe, expect, it } from 'vitest';
import { closedPanel } from './panelSearch';

describe('closing the panel beside a page', () => {
  it('on Alignment closes the open update first, the proposals under it next', () => {
    const both = { scope: 'all', panel: 'proposals', open: 'u1' };
    expect(closedPanel('/alignment', both)).toEqual({ scope: 'all', panel: 'proposals' });
    expect(closedPanel('/alignment', { scope: 'all', panel: 'proposals' })).toEqual({ scope: 'all' });
    expect(closedPanel('/alignment', { open: 'u1' })).toEqual({});
  });

  it('elsewhere closes the panel and keeps the page’s own open item', () => {
    expect(closedPanel('/company/growth', { panel: 'kpi:k1', open: 'x' })).toEqual({ open: 'x' });
    expect(closedPanel('/company/growth', { panel: 'kpi:k1' })).toEqual({});
  });
});
