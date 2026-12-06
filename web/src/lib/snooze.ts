/** When a snooze ends: a few hours, tomorrow morning, next Monday morning (the person's own clock). */
export function snoozeTimes(now = new Date()): { label: string; until: string }[] {
  const morning = (days: number) => {
    const d = new Date(now);
    d.setDate(d.getDate() + days);
    d.setHours(9, 0, 0, 0);
    return d;
  };
  const monday = (8 - now.getDay()) % 7 || 7;
  return [
    { label: 'In 3 hours', until: new Date(now.getTime() + 3 * 3600_000).toISOString() },
    { label: 'Tomorrow morning', until: morning(1).toISOString() },
    { label: 'Next week', until: morning(monday).toISOString() },
  ];
}
