import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { pipelinesQuery } from '@/features/tasks/routing';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { IconButton } from '@/kit/IconButton';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { Section } from '@/pagekinds';
import { checkMap, DONE, isProvider, rowsToSave, unshown, wordsFor, type MapDraftRow, type Provider, type TrackerStatus, type Words } from './model';
import { deleteSyncMap, saveSyncMap, syncConnectionsQuery, syncMapsQuery, trackerStatusesQuery, type StatusMap } from './queries';
import './sync.css';

/* Settings > Issue sync: how a pipeline's stages map to a tracker's statuses, in that tracker's words. Pick the
   pipeline, Jira or Linear, the connection and its scope (a Jira project, a Linear team); then one row per stage and
   one for finishing the task, each with the status it sends out and whether that status moves a task in. Saving is
   for whoever may change the pipeline; a map a task syncs through is kept as it is until that sync stops. */

const PROVIDER_OPTIONS = [
  { value: 'jira', label: 'Jira' },
  { value: 'linear', label: 'Linear' },
] as const;

export function IssueSyncSettings({ open }: { open?: string }) {
  const pipelines = useQuery(pipelinesQuery);
  const connections = useQuery(syncConnectionsQuery);
  const list = pipelines.data ?? [];
  const [pipelineId, setPipelineId] = useState(open ?? '');
  const [provider, setProvider] = useState<Provider>('jira');
  const [connectionId, setConnectionId] = useState('');
  const [scope, setScope] = useState('');
  const pipeline = list.find((p) => p.id === pipelineId) ?? list.find((p) => p.id === open) ?? list[0];
  const w = wordsFor(provider);
  const mine = (connections.data ?? []).filter((c) => c.provider === provider);
  const connection = mine.find((c) => c.connection_id === connectionId) ?? mine[0];
  const maps = useQuery(syncMapsQuery(pipeline?.id ?? ''));
  const saved = (maps.data ?? []).filter((m) => m.provider === provider);

  if (!pipeline) return null;
  return (
    <Section name="Issue sync" target="setting:issue-sync">
      <div className="sync-map-head">
        <Select label="Pipeline" value={pipeline.id} options={list.map((p) => ({ value: p.id, label: p.name }))} onValueChange={setPipelineId} />
        <Segmented
          label="Tracker"
          options={PROVIDER_OPTIONS}
          value={provider}
          onValueChange={(v) => {
            if (!isProvider(v)) return;
            setProvider(v);
            setConnectionId('');
            setScope('');
          }}
        />
        {mine.length > 0 && (
          <Select label="Connection" value={connection?.connection_id ?? null} options={mine.map((c) => ({ value: c.connection_id, label: c.name, meta: c.tenant }))} onValueChange={setConnectionId} />
        )}
        {connection && <Field label={w.scope} placeholder={w.scopeHint} value={scope} onValueChange={(v) => setScope(v.trim())} wide={false} autoComplete="off" />}
      </div>
      {connections.isError && !connection && (
        <div className="sync-note" role="alert">
          Couldn't read the {w.label} connections: {connections.error.message}{' '}
          <Button variant="plain" busy={connections.isFetching} onClick={() => void connections.refetch()}>
            Try again
          </Button>
        </div>
      )}
      {connections.isSuccess && !connection && (
        <Empty title={`No ${w.label} connection`} text={`Add ${w.label} in Tools as a company record integration with a read and write key.`} />
      )}
      {saved.length > 0 && (
        <p className="sync-note">
          Mapped: {saved.map((m) => `${(connections.data ?? []).find((c) => c.connection_id === m.connection_id)?.name ?? m.connection_id}${m.scope ? ` ${m.scope}` : ''}`).join(', ')}
        </p>
      )}
      {connection && maps.isError && (
        <p className="sync-note" role="alert">
          Couldn't read this pipeline's mappings: {maps.error.message}
        </p>
      )}
      {/* The draft starts from the saved map, so the table waits for the maps: a blank draft saved over them drops rows. */}
      {connection && maps.isSuccess && (
        <MapTable
          key={`${pipeline.id}|${provider}|${connection.connection_id}|${scope}`}
          pipelineId={pipeline.id}
          stages={pipeline.stages.map((s) => ({ id: s.id, name: s.name }))}
          mayChange={pipeline.mayChange}
          provider={provider}
          connectionId={connection.connection_id}
          scope={scope}
          saved={saved.find((m) => m.connection_id === connection.connection_id && m.scope.toUpperCase() === scope.toUpperCase())}
          words={w}
        />
      )}
    </Section>
  );
}

interface MapTableProps {
  pipelineId: string;
  stages: { id: string; name: string }[];
  mayChange: boolean;
  provider: Provider;
  connectionId: string;
  scope: string;
  saved?: StatusMap;
  words: Words;
}

/** Each stage once, then Finish task, then any further status a saved map gives one of them. */
function startRows(stages: { id: string }[], saved?: StatusMap): MapDraftRow[] {
  const ids = [...stages.map((s) => s.id), DONE];
  const from = (saved?.rows ?? []).map((r) => ({ stage_id: r.stage_id, status_id: r.status_id, inbound: !!r.inbound, outbound: !!r.outbound }));
  const out: MapDraftRow[] = [];
  for (const id of ids) {
    const mine = from.filter((r) => r.stage_id === id);
    out.push(...(mine.length ? mine : [{ stage_id: id, status_id: '', inbound: true, outbound: true }]));
  }
  return out;
}

/** The table for one pipeline, tracker, connection and scope. */
export function MapTable({ pipelineId, stages, mayChange, provider, connectionId, scope, saved, words: w }: MapTableProps) {
  const needsScope = provider === 'jira' && !scope;
  const statuses = useQuery({ ...trackerStatusesQuery(pipelineId, provider, connectionId, scope), enabled: mayChange && !needsScope });
  const [rows, setRows] = useState<MapDraftRow[]>(() => startRows(stages, saved));
  const [busy, setBusy] = useState(false);
  const all = [...stages, { id: DONE, name: 'Finish task' }];
  // the statuses the tracker offers, and any a saved row names that it no longer lists
  const known: TrackerStatus[] = [...(statuses.data ?? [])];
  for (const r of saved?.rows ?? []) if (!known.some((s) => s.id === r.status_id)) known.push({ id: r.status_id, name: r.status_name || r.status_id, category: r.category });
  const names = Object.fromEntries(known.map((s) => [s.id, s.name]));
  const check = checkMap(rows, all, names, w);
  const hidden = unshown(rows, all).map((id) => all.find((s) => s.id === id)?.name ?? id);
  const set = (i: number, change: Partial<MapDraftRow>) => setRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...change } : r)));

  const save = async () => {
    setBusy(true);
    try {
      await saveSyncMap({ id: saved?.id, pipeline_id: pipelineId, provider, connection_id: connectionId, scope, rows: rowsToSave(rows, known) });
      toast({ text: 'Mapping saved', kind: 'done' });
    } catch (e) {
      toast({ text: e instanceof Error ? e.message : "Couldn't save it", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  const remove = async () => {
    if (!saved) return;
    setBusy(true);
    try {
      await deleteSyncMap(pipelineId, saved.id);
      setRows(startRows(stages));
      toast({ text: 'Mapping removed', kind: 'done' });
    } catch (e) {
      toast({ text: e instanceof Error ? e.message : "Couldn't remove it", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };

  if (needsScope) return <p className="sync-note">Name the {w.scope.toLowerCase()} to map its {w.statuses}.</p>;
  const options = [{ value: '', label: 'Not mapped' }, ...known.map((s) => ({ value: s.id, label: s.name }))];
  return (
    <>
      <p className="sync-note">{w.sendLine}</p>
      {statuses.isError && (
        <p className="sync-note" role="alert">
          {statuses.error.message}
        </p>
      )}
      <div className="sync-map" role="table" aria-label={`Stages and ${w.label} ${w.statuses}`}>
        <div className="sync-map-row is-head" role="row">
          <span role="columnheader">Stage</span>
          <span role="columnheader">{w.status}</span>
          <span role="columnheader">To {w.label}</span>
          <span role="columnheader">From {w.label}</span>
          <span />
        </div>
        {rows.map((r, i) => {
          const name = all.find((s) => s.id === r.stage_id)?.name ?? r.stage_id;
          const first = rows.findIndex((o) => o.stage_id === r.stage_id) === i;
          const c = check.rows[i] ?? {};
          return (
            <div key={i} role="rowgroup">
              <div className={r.stage_id === DONE && first ? 'sync-map-row is-done' : 'sync-map-row'} role="row">
                <span className="sync-map-stage" role="cell">
                  {first ? name : ''}
                </span>
                <span role="cell">
                  <Select label={`${w.status} for ${name}`} labelHidden value={r.status_id} options={options} onValueChange={(v) => set(i, { status_id: v })} disabled={!mayChange} error={!!c.error} />
                </span>
                {/* on a phone the column heads are gone: each switch carries its direction beside it */}
                <span role="cell" className="sync-map-switch">
                  <span className="sync-map-dir" aria-hidden="true">
                    To {w.label}
                  </span>
                  <Switch label={`${name} sends it to ${w.label}`} labelHidden checked={r.outbound} onCheckedChange={(on) => set(i, { outbound: on })} disabled={!mayChange} />
                </span>
                <span role="cell" className="sync-map-switch">
                  <span className="sync-map-dir" aria-hidden="true">
                    From {w.label}
                  </span>
                  <Switch label={`It moves a task to ${name}`} labelHidden checked={r.inbound} onCheckedChange={(on) => set(i, { inbound: on })} disabled={!mayChange} />
                </span>
                <span role="cell">
                  {mayChange &&
                    (first ? (
                      <IconButton icon="plus" label={`Another ${w.status.toLowerCase()} for ${name}`} size="sm" quiet onClick={() => setRows((rs) => [...rs.slice(0, i + 1), { stage_id: r.stage_id, status_id: '', inbound: true, outbound: false }, ...rs.slice(i + 1)])} />
                    ) : (
                      <IconButton icon="close" label="Remove this row" size="sm" quiet onClick={() => setRows((rs) => rs.filter((_, j) => j !== i))} />
                    ))}
                </span>
              </div>
              {(c.error || c.note) && <p className={c.error ? 'sync-map-check is-error' : 'sync-map-check'}>{c.error ?? c.note}</p>}
            </div>
          );
        })}
      </div>
      <div className="sync-map-foot">
        <span className="sync-note">{hidden.length ? `Not shown in ${w.label}: ${hidden.join(', ')}` : `Every stage shows in ${w.label}`}</span>
        {mayChange && saved && (
          <Button variant="quiet" busy={busy} onClick={() => void remove()}>
            Remove
          </Button>
        )}
        {mayChange && (
          <Button variant="primary" busy={busy} disabled={!check.ok || !rowsToSave(rows, known).length} onClick={() => void save()}>
            Save
          </Button>
        )}
        {!mayChange && <span className="sync-note">Only someone who may change this pipeline maps it.</span>}
      </div>
    </>
  );
}
