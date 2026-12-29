/* What Escape or × on the panel beside a page leaves in the address. The panel is the page's `?panel=`, and `?open=`
   the page's own item, which stays; with no `?panel=` (Alignment's update beside the chart) `?open=` is the panel. */

export function closedPanel(search: Record<string, unknown>): Record<string, unknown> {
  const { panel, open, ...rest } = search;
  if (panel === undefined) return rest;
  return { ...rest, ...(open !== undefined && { open }) };
}
