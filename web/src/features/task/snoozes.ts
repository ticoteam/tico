const inDays = (n: number) => {
  const at = new Date();
  at.setHours(0, 0, 0, 0);
  at.setDate(at.getDate() + n);
  return at.toISOString();
};

/** Snooze's choices, each until the start of that day where the person is. The day is worked out as it is picked: a page
    left open overnight would else send yesterday's Tomorrow, already past. */
export const SNOOZES: readonly { label: string; until: () => string }[] = [
  { label: 'Tomorrow', until: () => inDays(1) },
  { label: 'Next week', until: () => inDays((8 - new Date().getDay()) % 7 || 7) },
  { label: 'In two weeks', until: () => inDays(14) },
  { label: 'In a month', until: () => inDays(30) },
];
