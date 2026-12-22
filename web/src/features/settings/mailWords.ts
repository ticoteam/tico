/* The words for a bot's mail settings and their values: a mail setup's (MailSetup.tsx) and a mandate's
   (MailMandate.tsx). */

const SETTING: Record<string, string> = {
  access: 'Mailbox access',
  mode: 'Sending',
  what: 'What it may send',
  to: 'To',
  daily_cap: 'Daily cap (agent)',
  max_outside_recipients: 'Outside recipients per email',
  pacing_seconds: 'Wait between sends',
  undo_seconds: 'Undo window',
  ask_new_address: 'Ask before a new address',
  ask_attachments: 'Ask before attachments',
  ask_many_recipients: 'Ask before many recipients',
  ask_outside_cc: 'Ask before an outside Cc',
  ask_legal_money: 'Ask on legal or money',
  ask_lint: 'Ask when a check flags it',
  second_review: 'Second review',
  blocked_recipients: 'Blocked recipients',
  owner_handles: 'Handled by their owner',
  who_can_ok: 'Who can OK',
  approvers: 'Approvers',
};

const VALUE: Record<string, string> = {
  none: 'None',
  read: 'Read',
  read_write: 'Read and write',
  never: 'Never',
  ask_first: 'Ask first',
  on_their_own: 'On its own',
  replies_only: 'Replies only',
  replies_and_new: 'Replies and new',
  anyone: 'Anyone',
  known_addresses: 'Known addresses',
  internal: 'Inside the company',
  bot_managers: "The agent's managers",
  inbox_admins: 'Inbox admins',
  named_people: 'Named people',
};

export const settingWord = (key: string) => SETTING[key] ?? key.replace(/_/g, ' ');

/** One value in words: "Read and write", "20", "2 minutes", "Yes", "2 addresses". */
export function valueWord(key: string, v: unknown): string {
  if (v === null || v === undefined) return 'Not set';
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  if (Array.isArray(v)) return v.length ? v.join(', ') : 'None';
  if (typeof v === 'number') {
    if (key.endsWith('_seconds')) return v === 0 ? 'None' : v % 60 === 0 ? `${v / 60} minute${v === 60 ? '' : 's'}` : `${v} seconds`;
    return v.toLocaleString('en-US');
  }
  const s = String(v);
  return VALUE[s] ?? s;
}

/** "21 Jan 2027", in UTC. */
export const shortDay = (at: string) => new Date(at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
