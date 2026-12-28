import { describe, expect, it } from 'vitest';
import { closedPanel } from './panelSearch';

describe('closing the panel beside a page', () => {
  it('on Alignment closes the open update', () => {
    expect(closedPanel({ scope: 'all', open: 'u1' })).toEqual({ scope: 'all' });
    expect(closedPanel({ open: 'u1' })).toEqual({});
  });

  it('elsewhere closes the panel and keeps the page’s own open item', () => {
    expect(closedPanel({ panel: 'kpi:k1', open: 'x' })).toEqual({ open: 'x' });
    expect(closedPanel({ panel: 'kpi:k1' })).toEqual({});
  });
});
