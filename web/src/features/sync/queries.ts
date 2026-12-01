import { queryOptions } from '@tanstack/react-query';
import { ApiError, operation } from '@/api/client';
import { keys, queryClient } from '@/data';
import type { MapRow, SyncPair, SyncPreview, TrackerStatus } from './model';

/* Two-way issue sync's reads and writes (backend/issue_sync_routes.py). Its answers are untyped in the contract, so
   each is read here as model.ts describes it. */

/** A status map (GET /api/v2/issue-sync/maps). */
export interface StatusMap {
  id: string;
  pipeline_id: string;
  provider: string;
  connection_id: string;
  scope: string;
  rows: MapRow[];
}

/** A connection a tracker syncs through (GET /api/v2/issue-sync/connections). */
export interface SyncConnection {
  provider: string;
  label: string;
  connection_id: string;
  name: string;
  tenant: string;
}

export type Field = 'title' | 'status';
export type Resolution = 'move_as_me' | 'keep_tico' | 'keep_external' | 'wait' | 'retry';

const syncKey = (task: string) => [...keys.tasks.detail(task), 'sync'] as const;

/** The task's live pair, or null when it syncs with nothing. */
export const taskSyncQuery = (task: string) =>
  queryOptions({
    queryKey: syncKey(task),
    queryFn: async ({ signal }) => ((await operation('GET /api/v2/tasks/{tid}/sync', { path: { tid: task } }, { signal })) as { pair: SyncPair | null }).pair,
  });

const settle = (task: string, pair: SyncPair | null | undefined) => {
  queryClient.setQueryData(syncKey(task), pair && pair.state !== 'detached' ? pair : null);
  void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(task) });
};

/** What syncing this link would do: who reads each side, where each starts, and the consent hash. */
export async function previewSync(task: string, link: string, titleOnly: boolean): Promise<SyncPreview> {
  const r = (await operation('POST /api/v2/tasks/{tid}/links/{lid}/sync', { path: { tid: task, lid: link }, body: { dry_run: true, title_only: titleOnly } })) as { preview: SyncPreview };
  return r.preview;
}

/** Consent to the preview shown: refused (preview_changed) when it no longer says what syncing would do. */
export async function consentSync(task: string, link: string, preview: SyncPreview, titleOnly: boolean): Promise<SyncPair> {
  const body = { dry_run: false, consent_hash: preview.consent_hash, title_only: titleOnly };
  const r = (await operation('POST /api/v2/tasks/{tid}/links/{lid}/sync', { path: { tid: task, lid: link }, body })) as { pair: SyncPair };
  settle(task, r.pair);
  return r.pair;
}

export async function stopSync(task: string, link: string): Promise<void> {
  await operation('DELETE /api/v2/tasks/{tid}/links/{lid}/sync', { path: { tid: task, lid: link } });
  settle(task, null);
}

/** A person's answer to a field that waits on them. `why` moves the held move past what it misses. */
export async function resolveSync(task: string, field: Field, choice: Resolution, why?: string, seen?: string): Promise<SyncPair> {
  const body = { field, choice, ...(why ? { why } : {}), ...(seen ? { seen } : {}) };
  try {
    const r = (await operation('POST /api/v2/tasks/{tid}/sync/resolve', { path: { tid: task }, body })) as { pair: SyncPair };
    settle(task, r.pair);
    return r.pair;
  } catch (e) {
    // The hold shows something newer than the answer was to: read it, so the person answers what it says now.
    if (e instanceof ApiError && e.code === 'hold_changed') void queryClient.invalidateQueries({ queryKey: syncKey(task), exact: true });
    throw e;
  }
}

/* ---------------------------------------------------------------- status maps */

const mapsKey = (pipeline: string) => ['issue-sync', 'maps', pipeline] as const;

export const syncMapsQuery = (pipeline: string) =>
  queryOptions({
    queryKey: mapsKey(pipeline),
    queryFn: async ({ signal }) => ((await operation('GET /api/v2/issue-sync/maps', { query: { pipeline_id: pipeline } }, { signal })) as { maps: StatusMap[] }).maps,
    enabled: !!pipeline,
  });

/** Read again each time the page opens: a connection added, changed or removed in Tools since then shows. */
export const syncConnectionsQuery = queryOptions({
  queryKey: ['issue-sync', 'connections'] as const,
  refetchOnMount: 'always',
  queryFn: async ({ signal }) => ((await operation('GET /api/v2/issue-sync/connections', {}, { signal })) as { connections: SyncConnection[] }).connections,
});

/** The statuses a tracker offers in one scope, read from it now. */
export const trackerStatusesQuery = (pipeline: string, provider: string, connection: string, scope: string) =>
  queryOptions({
    queryKey: ['issue-sync', 'statuses', pipeline, provider, connection, scope] as const,
    queryFn: async ({ signal }) =>
      (
        (await operation(
          'GET /api/v2/issue-sync/statuses',
          { query: { pipeline_id: pipeline, provider, connection_id: connection, scope } },
          { signal },
        )) as { statuses: TrackerStatus[] }
      ).statuses,
    enabled: !!pipeline && !!provider && !!connection,
    retry: false,
    staleTime: 60_000,
  });

/** Save the map: a new one, or new rows for one no task syncs through. */
export async function saveSyncMap(map: Omit<StatusMap, 'id'> & { id?: string }): Promise<StatusMap> {
  const r = map.id
    ? ((await operation('PUT /api/v2/issue-sync/maps/{mid}', { path: { mid: map.id }, body: { rows: map.rows } })) as { map: StatusMap })
    : ((await operation('POST /api/v2/issue-sync/maps', {
        body: { pipeline_id: map.pipeline_id, provider: map.provider, connection_id: map.connection_id, scope: map.scope, rows: map.rows },
      })) as { map: StatusMap });
  await queryClient.invalidateQueries({ queryKey: mapsKey(map.pipeline_id) });
  return r.map;
}

export async function deleteSyncMap(pipeline: string, id: string): Promise<void> {
  await operation('DELETE /api/v2/issue-sync/maps/{mid}', { path: { mid: id } });
  await queryClient.invalidateQueries({ queryKey: mapsKey(pipeline) });
}
