import type { QueryClient } from '@tanstack/react-query';
import { redirect } from '@tanstack/react-router';
import { directoryQuery } from '@/data';
import { ADD_STEPS, TABS, type AddStep, type Tab } from './tabs';
import { bareId, resolveWho, SEAT_PREFIX } from './model';
import { agentReposQuery, agentsQuery, computersQuery, dreamQuery, groupsQuery, instructionsQuery, latestUpdateQuery, openTasksQuery, peopleQuery, seatAgentQuery, showsPins, sidebarPinsQuery, slackQuery, taskTabsQuery } from './queries';

// What the routes, the shell and other features use before a teammate's page loads: the address check, the reads and
// a teammate's address. No components here: the first load imports this file, and a page comes through exports.ts.
export { agentsQuery, groupsQuery, computerStarts, machineLabel, computersQuery, openTasksQuery, ownerListQuery, pauseQuery, teammateAccessQuery, type AgentRow, type Computer, type OwnTask } from './queries';
export { moveAgentWithFeedback } from './actions';
export { teamSlug, whoHref, modelName, effortLabel, pickable, routeTo, startEffort } from './model';

export interface TeamSearch {
  tab?: Tab;
  add?: AddStep;
}

/** `?tab=settings|instructions|model|computer|screen|slack&add=pick|new|template|person`; anything else is dropped. */
export function validateTeamSearch(raw: Record<string, unknown>): TeamSearch {
  const out: TeamSearch = {};
  if (TABS.includes(raw.tab as Tab)) out.tab = raw.tab as Tab;
  if (ADD_STEPS.includes(raw.add as AddStep)) out.add = raw.add as AddStep;
  return out;
}

/** Where an old team link goes: there are no team pages; the menu shows the team (`?team=`), and Add teammate opens
    onto it when the link asked for it. */
export const teamAddress = (team: string, add?: AddStep) => ({ to: '/' as const, search: { team, ...(add ? { add } : {}) } });

/** `/team/<who>`'s first paint: who it is, then the one read the page it opens on draws. A failed read is the router's
    fault page (no access on a 403, as a person's Slack is for anyone but them and the owner). A team's address goes
    home, with the team shown in the menu. */
export async function loadWho(qc: QueryClient, who: string, tab: Tab | undefined, add?: AddStep): Promise<unknown> {
  // A requested seat's page draws its own states (a closed request is its empty page, not the router's fault page).
  if (who.startsWith(SEAT_PREFIX)) return qc.prefetchQuery(seatAgentQuery(who.slice(SEAT_PREFIX.length)));
  const dir = await qc.ensureQueryData(directoryQuery);
  // The groups are for an old team address, and for the Team line of Settings: no other page waits for them or falls with them.
  const found = resolveWho(who, dir, undefined) ?? resolveWho(who, dir, await qc.ensureQueryData(groupsQuery));
  if (found?.kind === 'team') throw redirect({ ...teamAddress(found.group.id, add), replace: true } as never);
  if (found?.kind === 'agent') {
    const slug = found.actor.slug ?? found.actor.id.slice(4);
    if (tab === 'computer' || tab === 'screen') return qc.ensureQueryData(computersQuery);
    if (tab === 'instructions') return qc.ensureQueryData(instructionsQuery(slug));
    if (tab === 'settings' || tab === 'model') {
      // What sits above other parts of Settings, started with the page so it does not push them down later.
      void qc.prefetchQuery(instructionsQuery(slug));
      void qc.prefetchQuery(agentReposQuery(slug));
      return Promise.all([qc.ensureQueryData(agentsQuery), qc.ensureQueryData(groupsQuery)]);
    }
    // Latest update and Dream are above its tasks: started with them, never waited for.
    void qc.prefetchQuery(latestUpdateQuery(slug));
    void qc.prefetchQuery(dreamQuery(slug));
    // Its sidebar, then its pins when a read of it shows any, started with its tasks but never waited for: a slow one
    // never holds the page (a failed read: the default, and no pins).
    const key = taskTabsQuery(slug).queryKey;
    void qc.prefetchQuery(taskTabsQuery(slug)).then(() =>
      qc.getQueryState(key)?.status === 'success' && showsPins(qc.getQueryData(key)?.widgets) ? qc.prefetchQuery(sidebarPinsQuery(slug)) : undefined,
    );
    return qc.ensureQueryData(openTasksQuery(found.actor.id));
  }
  if (found?.kind === 'person' && tab === 'settings') return Promise.all([qc.ensureQueryData(peopleQuery), qc.ensureQueryData(groupsQuery)]);
  if (found?.kind === 'person' && tab === 'slack') return qc.ensureQueryData(slackQuery(bareId(found.actor.id)));
  if (found) return qc.ensureQueryData(openTasksQuery(found.actor.id));
}

export { peopleQuery, sidebarPinsQuery } from './queries';
