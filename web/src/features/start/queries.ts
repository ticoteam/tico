import { queryOptions, type QueryClient } from '@tanstack/react-query';
import { ApiError, api, operation } from '@/api/client';
import type { GetConfigResponse, GitHubApp, GitHubAppFinished, GitHubAppSetup } from '@/api/schema';
import { configQuery, keys, meQuery, queryClient, quietRoot, write } from '@/data';
import { ticoRoomQuery } from '@/conversation';
import { addSubscription, providersQuery, saveOpenRouter, subscriptionsQuery } from '@/features/settings/routing';

/* ---------------------------------------------------------------- where a person lands */

/** GET /api/v2/config also says whether the owner still owes the first run (backend/onboarding.py config_view). */
export type StartConfig = GetConfigResponse & { onboarding_needed?: boolean };

export const needsSetup = (config: GetConfigResponse | undefined | null): boolean => !!(config as StartConfig | null | undefined)?.onboarding_needed;

/** Signed in: Tasks, with the first run open over it while setup is owed. Not signed in: null (the root's gate answers).
    Only the person is waited for: the config is asked for and not awaited, so Tasks starts its own reads at once, and
    `setup` says what a config already held says (the shell opens the first run from the config when it comes). */
export async function landing(qc: QueryClient): Promise<{ setup: boolean } | null> {
  try {
    await qc.ensureQueryData(meQuery);
  } catch {
    return null;
  }
  void qc.prefetchQuery(configQuery);
  return { setup: needsSetup(qc.getQueryData(configQuery.queryKey)) };
}

/** Why the app cannot open, from what GET /api/v2/me answered. */
export type StartScreenKind = 'signin' | 'signed-out' | 'refused' | 'down' | 'timed-out';

export function screenFor(error: unknown): StartScreenKind | null {
  if (!error) return null;
  if (!(error instanceof ApiError)) return 'down';
  if (error.status === 401) return error.signIn ? 'signin' : 'signed-out';
  if (error.status === 403) return 'refused';
  return 'down';
}

/** Read the person and the directory again (Try again on a boot failure); what failed stays shown while it reads. */
export function retryStart(): void {
  void queryClient.refetchQueries({ queryKey: keys.me() });
  void queryClient.refetchQueries({ queryKey: keys.directory() });
}

/* ---------------------------------------------------------------- first run (GET/PUT /api/v2/setup) */
// /api/v2/setup and its writes are outside the v2 contract (no api_v2 mark in backend/account_routes.py): they stay on `api`.

export interface SetupNames {
  company_name: string;
  app_name: string;
  assistant_name: string;
  owner_name: string;
  team_domain: string;
  website: string;
}
export interface SetupRecord {
  names: SetupNames;
  answers: Record<string, unknown>;
  selected: Record<string, unknown>;
  completed: string | null;
  needed: boolean;
  /** A setup file made the company (an install from before setup files were retired); its owner still goes live here
      (backend/onboarding.py `needed`). */
  live_owed?: boolean;
  /** The tools the owner named in setup, by name only (no sign-in or key): Tools lists them as not connected. */
  tools?: { named: NamedTool[]; answered: '' | 'done' | 'skipped' };
  /** A brief from the site was given (POST /api/v2/setup/brief) and, once the company is live, applied: its goal,
      owners, plans and first drafts (backend/setup_brief_apply.py). */
  brief?: { given: boolean; applied: boolean };
}

export type ToolRow = 'chat' | 'tasks' | 'crm' | 'also' | 'other';
/** A tool named in setup: a pick's own id, or '' for one typed under Other (the server makes its id). */
export interface NamedTool {
  id: string;
  name: string;
  row: ToolRow | (string & {});
}

const SETUP = ['setup'] as const;

/** The setup record. Refetched on the `setup` signal. */
export const setupQuery = queryOptions({
  queryKey: SETUP,
  queryFn: ({ signal }) => api.get<SetupRecord>('/api/v2/setup', { signal }),
});

/** A PUT replaces names, answers and choices whole, so each save sends the record as held with its change. */
const draftOf = (r: SetupRecord) => ({ names: r.names, answers: r.answers, selected: r.selected });

/**
 * The owner's finish: the owner's "Set up my company." goes to Tico in the same write, and Tico sets the rest up with the
 * owner in its chat. Names, setup state and Tico change for the whole app, so they are read again.
 */
export async function finishSetup(): Promise<void> {
  const record = await queryClient.fetchQuery(setupQuery);
  // A finish whose answer was lost already completed it: the starting team is saved once.
  if (!record.completed) {
    // No seat starts on a guess: Tico asks what winning looks like first, then hires for it (its set-up-the-company skill).
    const next: SetupRecord = { ...record, selected: {} };
    await write<SetupRecord>({
      key: SETUP,
      optimistic: () => next,
      send: (idem) => api.put<SetupRecord>('/api/v2/setup', draftOf(next), { idempotencyKey: idem }),
    });
  }
  // The hand-off is in the finish's own write (backend/onboarding.py `complete`, hand_off): a reload or a lost answer
  // cannot leave it live with no one asked.
  await api.post('/api/v2/setup/complete', { hand_off: true });
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: SETUP }),
    queryClient.invalidateQueries({ queryKey: configQuery.queryKey }),
    queryClient.invalidateQueries({ queryKey: keys.directory() }),
    // Finishing turns Tico on (backend/onboarding.py `_activate_bootstrap`): its power and room are read again.
    queryClient.invalidateQueries({ queryKey: ['tico'] }),
    queryClient.invalidateQueries({ queryKey: ticoRoomQuery.queryKey }),
  ]);
}

/** Keep the file local to the preview until the owner confirms. Only the server's setup record is cached.
    A 409 rereads the plan saved by another tab. Never include the file or a server echo of it in an error. */
export async function importPlan(brief: unknown): Promise<string | null> {
  try {
    await write<SetupRecord>({
      key: SETUP,
      wait: true,
      optimistic: (current: SetupRecord | undefined) => current,
      send: (idem) => api.post<SetupRecord>('/api/v2/setup/brief', { brief }, { idempotencyKey: idem }),
      settle: (_current, answer) => answer,
    });
    return null;
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) return 'This company already has a plan or has finished setup. Nothing was replaced.';
    if (err instanceof ApiError && [400, 413, 422].includes(err.status)) return 'Tico couldn’t use this plan. Check it on tico.dev and download a new copy.';
    return 'Couldn’t confirm the import. Check your connection and retry the same plan.';
  }
}

/** The answer to "What tools do you use?": the names picked, or skipped. Shown once the server has it (a name that looks
    like a key is refused, 422 `looks_like_key`, and nothing is kept); its answer is the whole record. */
export function saveTools(named: { id: string; name: string; row: ToolRow }[], skip: boolean): Promise<SetupRecord> {
  return write<SetupRecord>({
    key: SETUP,
    wait: true,
    optimistic: (current: SetupRecord | undefined) => current,
    send: (idem) => api.put<SetupRecord>('/api/v2/setup/tools', { named, skip }, { idempotencyKey: idem }),
    settle: (_current, answer) => answer,
  });
}

export type KeyKind = 'anthropic_key' | 'openai_key' | 'openrouter_key';

/** A pasted API key goes to the same list as a connected plan: the company's own (Decide uses it too), or the owner's.
    An OpenRouter key is Tico's own. */
export async function saveKey(kind: KeyKind, secret: string, company?: boolean): Promise<void> {
  if (kind === 'openrouter_key') return saveOpenRouter(secret);
  await addSubscription(kind, secret, undefined, company ? '' : undefined);
  void queryClient.invalidateQueries({ queryKey: providersQuery.queryKey });
  await queryClient.invalidateQueries({ queryKey: subscriptionsQuery.queryKey });
}

/* ---------------------------------------------------------------- GitHub (backend/github_app.py, docs/github-app.md) */

// No topic carries the App's state: read again after the owner's own changes and on a reconnect.
quietRoot('github');

/** The company's GitHub App: connected or not, which account, what it may do. The owner only. */
export const githubQuery = queryOptions({
  queryKey: ['github', 'app'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/github/app', {}, { signal }),
});

const rereadGithub = () =>
  Promise.all([queryClient.invalidateQueries({ queryKey: ['github'] }), queryClient.invalidateQueries({ queryKey: ['tools'] })]);

// The manifest read is in the v2 contract but answers JSON or, with html=true, a page, so it is not in ApiOperations: it stays on `api`.
/** What GitHub makes the App from, with its single-use state. Never cached: the state stays with the press that asked. */
export function githubSetup(org: string, administration: boolean): Promise<GitHubAppSetup> {
  const q = new URLSearchParams({ administration: String(administration) });
  if (org) q.set('org', org);
  return api.get<GitHubAppSetup>(`/api/v2/github/app/manifest?${q}`);
}

/** The key that seals the App's secrets is lost: drop what it sealed (the App and directory sync keys). */
export const replaceGithubKey = () => operation('POST /api/v2/github/app/replace-lost-key');

/** GitHub came back with no session and its code waits on the server: exchange it. Answers GitHub's install page. */
export async function finishGithub(state: string): Promise<GitHubAppFinished> {
  const done = await operation('POST /api/v2/github/app/finish', { body: { state } });
  await rereadGithub();
  return done;
}

/** After accepting a permission on GitHub: GitHub is asked again, and the answer replaces the state held. */
export async function checkGithub(): Promise<GitHubApp> {
  const app = await operation('POST /api/v2/github/app/check-permissions');
  queryClient.setQueryData(githubQuery.queryKey, app);
  return app;
}

/** GitHub's page where the owner lets Tico create repositories in a personal account. */
export const githubAuthorizeLink = () => operation('GET /api/v2/github/app/authorize-link');

/** Forget the App here; it stays on GitHub until deleted there. */
export async function disconnectGithub() {
  const done = await operation('POST /api/v2/github/app/disconnect');
  await rereadGithub();
  return done;
}
