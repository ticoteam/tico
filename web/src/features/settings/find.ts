import { hitScore } from '@/search/results';
import { NAV, type SectionId } from './sections';

/* Where to change something, for Search and for Settings' own box: every section, and the settings people look for
   inside them, by name or by what else they are called. A setting opens on its own line (`?open=setting:…`, the line's
   `target`); a few that live on another page open there. search.test.ts holds each to a line that is drawn. */

export interface Place {
  name: string;
  /** What else it is called. */
  words?: string;
  /** The section itself; without it, one setting. */
  section?: SectionId;
  to: string;
  /** Only an owner or admin may change it. */
  admin?: boolean;
  forEach?: 'person' | 'agent' | 'computer';
}

const SECTION_WORDS: Record<SectionId, string> = {
  general: '',
  people: 'invite add users members teammates team email role admin owner remove',
  agents: 'bots',
  computers: 'machines mac server cloud runner device',
  providers: 'models plans subscriptions claude anthropic chatgpt openai codex gemini antigravity openrouter api keys',
  'issue-sync': 'jira linear',
  modules: 'finance turn off',
  social: 'accounts posts linkedin twitter x instagram facebook youtube tiktok',
  account: 'profile name photo email sign out',
  security: '',
  billing: 'invoices receipts payment card credit balance statement',
  status: 'health',
  changelog: "what's new release notes",
};

const line = (section: SectionId, target: string, name: string, words?: string, admin?: 'admin'): Place => ({
  name,
  words,
  to: `/settings/${section}?open=setting:${target}`,
  admin: !!admin,
});

export const SETTINGS: readonly Place[] = [
  line('general', 'company', 'Company name', 'rename', 'admin'),
  line('general', 'icon', 'Company icon', 'logo picture', 'admin'),
  line('general', 'tico', 'Version', 'update upgrade desktop app open at login'),
  line('general', 'page-owners', 'Page owners', '', 'admin'),
  line('general', 'repositories', 'Repositories', 'github git code', 'admin'),
  line('general', 'privacy', 'Privacy', 'share stats usage count telemetry', 'admin'),
  { name: 'Can add people', to: '/settings/people', admin: true, forEach: 'person' },
  { name: 'Can create agents', to: '/settings/people', admin: true, forEach: 'person' },
  { name: 'Fallback model', to: '/settings/agents', forEach: 'agent' },
  { name: 'Turns at once', to: '/settings/computers', forEach: 'computer' },
  line('people', 'joining', 'Who can join', 'sign up domain', 'admin'),
  line('people', 'directory-sync', 'Directory sync', 'google workspace microsoft entra azure okta scim sso', 'admin'),
  line('agents', 'defaults', 'Default models', 'new agent meetings', 'admin'),
  line('agents', 'retired', 'Retired agents', 'deleted archived restore'),
  line('computers', 'cloud-pool', 'Tico machines', 'cloud pool burst overflow scaling always on', 'admin'),
  line('computers', 'sleep', 'Sleep when idle', 'awake', 'admin'),
  line('providers', 'fallback', 'Agent Tools', 'key gateway pay as you go search', 'admin'),
  line('account', 'notify_browser', 'Notifications', 'alerts push browser'),
  line('account', 'email_digest', 'Daily email summary', 'digest notifications'),
  line('account', 'assistant_ask_first', 'Ask before acting', 'assistant approve'),
  line('account', 'agent_approvals', 'Agents approve on my behalf', 'agent approve ok send token mcp'),
  line('account', 'theme', 'Appearance', 'theme dark mode light colors'),
  line('account', 'motion', 'Motion', 'animations reduce'),
  line('account', 'tokens', 'API tokens', 'keys personal access cli mcp'),
  line('security', 'screening', 'Screening', 'prompt injection patterns mail', 'admin'),
  line('security', 'support', 'Tico support access', 'sign in help', 'admin'),
  { name: 'Monitor', words: 'activity requests refusals', to: '/settings/status?view=monitor', admin: true },
  { name: 'History', words: 'audit log changes', to: '/settings/status?view=history' },
  { name: 'Access', words: 'permissions roles', to: '/permissions' },
  { name: 'Budgets', words: 'spend spending limits caps cost', to: '/permissions?tab=caps' },
  { name: 'Usage', words: 'spend cost tokens', to: '/company/usage' },
  { name: 'Apps', words: 'integrations connect connections tools slack gmail google github', to: '/library/tools' },
];

const SECTIONS: readonly Place[] = NAV.flatMap((n) =>
  n ? [{ name: n[1], words: SECTION_WORDS[n[0]], section: n[0], to: `/settings/${n[0]}` }] : [],
);

/** What Search calls it: "Settings, Billing". A page outside Settings keeps its own name. */
export const placeTitle = (p: Place): string => (p.to.startsWith('/settings/') ? `Settings, ${p.name}` : p.name);

/** The places that answer the words, best first, without those only an admin may change for anyone else, nor Billing where
    the company has none. The word "settings" says nothing of which one: alone it lists the sections. */
export function findPlaces(q: string, admin: boolean, billing: boolean): Place[] {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const told = words.filter((w) => !'settings'.startsWith(w)).join(' ');
  const from = told ? [...SECTIONS, ...SETTINGS] : words.length ? SECTIONS : [];
  const find = (p: Place) => (told ? hitScore({ title: p.name, words: p.words }, told) : hitScore({ title: placeTitle(p), name: p.name }, q));
  return from
    .filter((p) => (admin || !p.admin) && (billing || p.section !== 'billing'))
    .map((p, i) => ({ p, i, s: find(p) }))
    .filter((x) => x.s > 0)
    .sort((a, b) => b.s - a.s || a.i - b.i)
    .map((x) => x.p);
}
