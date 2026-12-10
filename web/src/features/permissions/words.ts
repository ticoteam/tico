/* Access & Budgets in plain words: the server's levels, sources, request states and log objects as a founder reads
   them. Nothing here names an internal id: an unknown value falls back to readable words, never to the raw key. */

export type Levels = { see?: boolean; read?: boolean; write?: boolean; manage?: boolean };

type Level = 'manage' | 'write' | 'read' | 'see' | 'none';

const LEVEL_OF: Readonly<Record<string, Level>> = {
  manage: 'manage',
  admin: 'manage',
  owner: 'manage',
  read_write: 'write',
  write: 'write',
  send: 'write',
  read: 'read',
  see: 'see',
  none: 'none',
};

const LEVEL_WORDS: Readonly<Record<Level, string>> = {
  manage: 'Can manage',
  write: 'Read & write',
  read: 'Read only',
  see: 'Can see',
  none: 'No access',
};

/* The same levels inside a sentence: "asked for read & write access". */
const ASKED_WORDS: Readonly<Record<Level, string>> = {
  manage: 'manage',
  write: 'read & write',
  read: 'read',
  see: 'see',
  none: 'no',
};

function levelOf(level: string | Levels): Level {
  if (typeof level !== 'string') {
    if (level.manage) return 'manage';
    if (level.write) return 'write';
    if (level.read) return 'read';
    return level.see ? 'see' : 'none';
  }
  return LEVEL_OF[level.trim().toLowerCase()] ?? 'read';
}

/** The highest level, as a label: "Can manage", "Read & write", "Read only", "Can see". */
export const levelWords = (level: string | Levels): string => LEVEL_WORDS[levelOf(level)];

/** The level inside a sentence: "read & write". */
export const askedWords = (level: string): string => ASKED_WORDS[levelOf(level)];

const SOURCE_WORDS: Readonly<Record<string, string>> = {
  'direct grant': 'given directly',
  'explicit grant': 'given directly',
  'group grant': 'from their team',
  'owner/admin': 'as an admin',
  'bot owner': 'owns it',
  'bot manager': 'manages it',
  'account holder': 'holds the account',
  'org chart (direct access)': 'from the org chart',
  'explicit audience': 'shared with them',
  everyone: 'open to everyone',
  'everyone can read': 'open to everyone',
  self: 'themself',
  'reply-back rule': 'can reply back',
  'implicit access': 'through their work',
  'team repository': 'from their team',
  'page maintainer': 'looks after the page',
  'page writer': 'can edit the page',
  'readable page': 'can read the page',
  'own mailbox': 'their own',
  'shared inbox (admin)': 'as an admin',
  'shared calendar grant': 'shared with them',
  'group calendar grant': 'from their team',
  'tool admin': 'as an admin',
  visible: 'can see it',
  'not granted': 'not given',
};

/** Where access comes from, quietly: "from Engineering", "given directly". */
export function sourceWords(source: string | null | undefined): string {
  const s = (source ?? '').trim();
  if (!s) return '';
  const known = SOURCE_WORDS[s.toLowerCase()];
  if (known) return known;
  const mode = /^repo mode \((.+)\)$/i.exec(s);
  if (mode) return mode[1] === 'own' ? 'its own repositories' : `repositories: ${mode[1]}`;
  return s.charAt(0).toLowerCase() + s.slice(1);
}

const ROLE_WORDS: Readonly<Record<string, string>> = {
  owner: 'Owner',
  admin: 'Admin',
  member: 'Member',
  guest: 'Guest',
  viewer: 'Viewer',
  bot: 'Agent',
  agent: 'Agent',
};

/** A role as a word: "Owner", "Member". */
export function roleWords(role: string | null | undefined): string {
  const r = (role ?? '').trim().toLowerCase();
  if (!r) return '';
  return ROLE_WORDS[r] ?? r.charAt(0).toUpperCase() + r.slice(1).replace(/_/g, ' ');
}

const STATE_WORDS: Readonly<Record<string, string>> = {
  open: 'Waiting',
  granted: 'Granted',
  declined: 'Denied',
  denied: 'Denied',
  withdrawn: 'Withdrawn',
  taken_back: 'Taken back',
  expired: 'Expired',
};

/** A request's state as its pill says it: "Waiting", "Granted", "Denied". */
export function stateWords(state: string): string {
  return STATE_WORDS[state] ?? (state ? state.charAt(0).toUpperCase() + state.slice(1).replace(/_/g, ' ') : '');
}

/** The kind of thing a request names, for its second line when it gave no reason. */
export function kindWords(kind: string): string {
  const k = kind.toLowerCase();
  if (k === 'bot' || k === 'agent') return 'an agent';
  if (k === 'repo' || k === 'repository') return 'a repository';
  if (k === 'credential' || k === 'login') return 'a key or login';
  if (k === 'tool') return 'a tool';
  if (k === 'page') return 'a page';
  if (k === 'group' || k === 'team') return 'a team';
  return k ? `a ${k.replace(/_/g, ' ')}` : 'something';
}

const NOUN: Readonly<Record<string, string>> = {
  human: 'A person',
  bot: 'An agent',
  group: 'A team',
  tool: 'A tool',
  credential: 'A key or login',
  repo: 'A repository',
  page: 'A page',
};

/** A log row's object in words, its ids resolved through `nameOf` ("bot:scout:access" is "Scout's access"). */
export function changeWords(object: string, nameOf: (ref: string) => string | undefined): string {
  if (/^(access\.|rule)/.test(object)) return 'Company access rules';
  const access = object.endsWith(':access');
  const ref = access ? object.slice(0, -':access'.length) : object;
  const [kind = '', ...rest] = ref.split(':');
  const id = rest.join(':');
  const what = nameOf(ref) ?? (kind === 'repo' && id ? id : NOUN[kind]) ?? 'Access';
  return access ? `${what}'s access` : what;
}
