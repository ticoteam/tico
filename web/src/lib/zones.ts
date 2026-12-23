/** Every time zone this browser knows, with UTC and the one in use, for a picker. */
export function zones(now: string): Array<{ value: string; label: string }> {
  const all = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
  return [...new Set([...all, 'UTC', now])].filter(Boolean).map((z) => ({ value: z, label: z.replace(/_/g, ' ') }));
}
