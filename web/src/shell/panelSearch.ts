/* What Escape or × on the panel beside a page leaves in the address. The panel is the page's `?panel=`; on Alignment an
   update opened beside the chart (`?open=`) is drawn over it, so that one closes first, and the proposals under it
   come back. Elsewhere `?open=` is the page's own item and stays. */

export function closedPanel(path: string, search: Record<string, unknown>): Record<string, unknown> {
  const { panel, open, ...rest } = search;
  if (path === '/alignment' && open !== undefined) return { ...rest, ...(panel !== undefined && { panel }) };
  if (panel === undefined) return rest;
  return { ...rest, ...(open !== undefined && { open }) };
}
