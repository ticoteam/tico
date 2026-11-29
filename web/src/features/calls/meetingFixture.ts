import type { Meeting } from './queries';

/** A meeting answer for tests: the fields the server always computes (media.view), at their empty values. */
export const meetingAnswer = (p: Partial<Meeting> & Pick<Meeting, 'id' | 'title' | 'review_state'>): Meeting => ({
  notes: '',
  transcript_readable: '',
  meeting_context: '',
  delivery: null,
  version: 1,
  turns: [],
  can_edit: false,
  outcome: { bot: null, task_id: null, status: 'not_sent', summary: 'Not sent to a bot yet.' },
  outbox: { doc: [], task: [], feature: [] },
  live_meeting_id: null,
  ...p,
});
