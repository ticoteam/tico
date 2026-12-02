// Calendar, meetings and calls: what a conversation draws (its call card and head, Tico's call), which loads with the
// first page. The pages and the shell's call surfaces are in pages.ts, so their code comes with their route.
export { AssistantCall, CallCard, ThreadCallHead, callCard, callCardOf, type ThreadCallHeadProps } from './ThreadCall';
export { calendarSearch, rangeOf, type CalendarSearch, type CalView } from './model';
export { eventsQuery, meetingsQuery, callQuery, liveCallsQuery, ringingQuery } from './queries';
export { isActive as isCallActive, useCall } from './session';
export { TOGGLE_MUTE } from './routing';
