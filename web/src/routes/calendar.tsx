import { createFileRoute } from '@tanstack/react-router';
import { CalendarPage } from '@/features/calls/pages';
import { calendarSearch, loadCalendar } from '@/features/calls/routing';

/** Calendar: `?view=` day, 3day, week, month or list; `?date=` the day it shows; `?panel=event:<id>`,
    `meeting:<id>` or `rules:<slug>` beside; `?who=` whose calendars (your own without it); `?off=` event types put away. */
export const Route = createFileRoute('/calendar')({
  validateSearch: calendarSearch,
  loaderDeps: ({ search: { view, date, review, q, has, panel, who } }) => ({ view, date, review, q, has, panel, who }),
  loader: ({ context, deps }) => loadCalendar(context.queryClient, deps),
  component: CalendarPage,
});
