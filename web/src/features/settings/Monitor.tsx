import { keepPreviousData, useQueries, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { Fragment, useCallback, useEffect, useState } from 'react';
import type { MonitorActivityDetail, MonitorActivityItem } from '@/api/schema';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Link as To } from '@/kit/Link';
import { useCards } from '@/kit/Popover';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { copyText } from '@/lib/clipboard';
import { faultHides, ReadFault, SkRows, StateBody } from '@/pagekinds';
import { NO_ACCESS, useAdminAccess } from './parts';
import {
  monitorActivityQuery,
  monitorDetailQuery,
  monitorPeopleQuery,
  monitorRefusalsQuery,
  type MonitorFilter,
  type MonitorRange,
  type MonitorSearch,
  type MonitorTab,
} from './queries';
import './monitor.css';

/* Settings › Monitor: compact activity, people, and refusal debugging for owners and admins. */

const RANGES = [
  { value: '24h', label: '24h' },
  { value: '7d', label: '7d' },
  { value: '30d', label: '30d' },
] as const;

function toneOf(status: MonitorActivityItem['status']): 'ok' | 'warn' | 'bad' | 'soft' {
  if (status === 'soft_refusal') return 'soft';
  if (status === 'hard_refusal' || status === 'tool_error' || status === 'failed') return 'bad';
  if (status === 'queue_refused' || status === 'silent' || status === 'user_retry' || status === 'queued') return 'warn';
  return 'ok';
}

function fmtLatency(ms: number | null | undefined): string {
  if (ms == null) return '';
  return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`;
}

function HighlightedReply({ text, phrase }: { text: string; phrase: string }) {
  if (!text) return <span className="mon-muted">(No reply posted)</span>;
  if (!phrase) return <>{text}</>;
  const idx = text.toLowerCase().indexOf(phrase.toLowerCase());
  if (idx < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, idx)}
      <span className="mon-hl">{text.slice(idx, idx + phrase.length)}</span>
      {text.slice(idx + phrase.length)}
    </>
  );
}

function TracePanel({ itemId }: { itemId: string | undefined }) {
  const detailQ = useQuery({ ...monitorDetailQuery(itemId ?? ''), enabled: !!itemId });

  if (!itemId) {
    return (
      <div className="mon-card">
        <Empty title="Select an item to inspect its trace" />
      </div>
    );
  }
  if (detailQ.isPending && !detailQ.data) {
    return (
      <div className="mon-card mon-detail">
        <SkRows rows={5} />
      </div>
    );
  }
  const d: MonitorActivityDetail | undefined = detailQ.data;
  if (!d) {
    return (
      <div className="mon-card">
        <Empty title="Could not load trace" />
      </div>
    );
  }

  const tone = toneOf(d.status);
  const copyJson = async () => {
    const payload = JSON.stringify(
      {
        id: d.id,
        at: d.at,
        person: d.person_name,
        bot: d.bot_name,
        channel: d.channel,
        status: d.status,
        rule: d.rule,
        latency_ms: d.latency_ms,
        model: d.model,
        attempt_id: d.attempt_id,
        steps: d.steps,
      },
      null,
      2,
    );
    const copied = await copyText(payload);
    toast(copied ? { text: 'Copied trace', kind: 'done' } : { text: 'Clipboard unavailable', kind: 'failed' });
  };

  return (
    <div className="mon-card mon-detail" data-testid="monitor-trace">
      <div className="mon-detail-head">
        <div>
          <div className="mon-detail-title">
            <span>{d.person_name}</span>
            <span className="mon-muted">→</span>
            <span>{d.bot_name}</span>
            <span className={`mon-tag is-${tone}`}>{d.status_label}</span>
          </div>
          <div className="mon-detail-sub">
            {d.channel} · <Ago at={d.at} />
            {d.latency_ms != null ? ` · ${fmtLatency(d.latency_ms)}` : ''}
            {d.model ? (
              <>
                {' '}
                · <span className="mon-mono">{d.model}</span>
              </>
            ) : null}
          </div>
        </div>
        <div className="mon-detail-acts">
          {d.thread_link ? (
            <To href={d.thread_link} className="verb">
              Open thread
            </To>
          ) : null}
        </div>
      </div>

      {d.issue_title ? (
        <div className={`mon-note is-${tone}`}>
          <strong>{d.issue_title}</strong>
          {d.issue_body}
        </div>
      ) : null}

      <div className="mon-convo">
        <div className="mon-bubble">
          <div className="mon-bubble-lbl">{d.person_name}</div>
          <div>{d.query}</div>
        </div>
        <div className="mon-bubble is-bot">
          <div className="mon-bubble-lbl">
            {d.bot_name}
            {d.computer ? ` · ${d.computer}` : ''}
          </div>
          <div>
            <HighlightedReply text={d.reply} phrase={d.reply_highlight} />
          </div>
        </div>
      </div>

      <div>
        <div className="mon-trace-head">
          <span className="mon-lbl">Trace</span>
          <button type="button" className="verb is-quiet" onClick={() => void copyJson()}>
            Copy trace
          </button>
        </div>
        <div className="mon-trace">
          {d.steps.map((s, idx) => (
            <div className="mon-step" key={`${idx}-${s.text}`}>
              <span className={`mon-dot is-${s.state}`} />
              <div className="mon-step-body">
                <div>{s.text}</div>
                {s.error ? <div className="mon-err">{s.error}</div> : null}
              </div>
              <span className="mon-step-meta">{s.meta}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

export function Monitor({ search }: { search: MonitorSearch }) {
  const admin = useAdminAccess();
  const cards = useCards();
  const navigate = useNavigate();

  const tab: MonitorTab = search.tab ?? 'activity';
  const range: MonitorRange = search.range ?? '24h';
  const filter: MonitorFilter = search.filter ?? 'all';
  const person = search.person ?? '';
  const bot = search.bot ?? '';
  const qParam = search.q ?? '';
  const open = search.open;

  const [draftQ, setDraftQ] = useState(qParam);
  const [prevQ, setPrevQ] = useState(qParam);
  if (prevQ !== qParam) {
    setPrevQ(qParam);
    setDraftQ(qParam);
  }

  const scopeKey = `${range}|${filter}|${person}|${bot}|${qParam}`;
  const [cursors, setCursors] = useState<string[]>([]);
  const [prevScope, setPrevScope] = useState(scopeKey);
  if (prevScope !== scopeKey) {
    setPrevScope(scopeKey);
    setCursors([]);
  }

  const setSearch = useCallback(
    (patch: Partial<MonitorSearch>) => {
      void navigate({
        to: '.',
        search: (prev: Record<string, unknown>) => {
          const next: Record<string, unknown> = { ...prev, ...patch };
          if (next.tab === 'activity') delete next.tab;
          if (next.range === '24h') delete next.range;
          if (next.filter === 'all') delete next.filter;
          for (const k of ['person', 'bot', 'q', 'open'] as const) {
            if (!next[k]) delete next[k];
          }
          return next;
        },
        replace: true,
        resetScroll: false,
      });
    },
    [navigate],
  );

  useEffect(() => {
    if (draftQ === qParam) return;
    const t = setTimeout(() => setSearch({ q: draftQ.trim() || undefined }), 220);
    return () => clearTimeout(t);
  }, [draftQ, qParam, setSearch]);

  const allowed = admin === true;

  const activityPages = useQueries({
    queries: ['', ...cursors].map((before) => ({
      ...monitorActivityQuery({ range, filter, person, bot, q: qParam, before }),
      enabled: Boolean(allowed) && tab === 'activity',
      placeholderData: keepPreviousData,
    })),
  });
  const peopleQ = useQuery({
    ...monitorPeopleQuery(range),
    enabled: Boolean(allowed) && tab === 'people',
    placeholderData: keepPreviousData,
  });
  const refusalsQ = useQuery({
    ...monitorRefusalsQuery(range),
    enabled: Boolean(allowed) && tab === 'refusals',
    placeholderData: keepPreviousData,
  });

  if (!allowed) {
    return (
      <StateBody state={admin === undefined ? 'loading' : 'no-access'} title="Monitor" noAccess={NO_ACCESS} skeleton={<SkRows rows={4} />}>
        {null}
      </StateBody>
    );
  }

  const firstActivity = activityPages[0]?.data;
  const lastActivity = activityPages.at(-1);
  const items = activityPages.flatMap((p) => p.data?.items ?? []);
  const activeCounts =
    tab === 'people' ? peopleQ.data?.counts : tab === 'refusals' ? refusalsQ.data?.counts : firstActivity?.counts;
  const counts = activeCounts ?? firstActivity?.counts ?? peopleQ.data?.counts ?? refusalsQ.data?.counts;
  const botOptions = firstActivity?.bots ?? [];
  const nextCursor = lastActivity?.data?.next ?? null;
  // a phone has no room beside the list: the trace opens under its row, or over the list for one that is not in it
  const selectedId = open || (cards ? undefined : items[0]?.id);
  const traceInList = cards && (!open || !!activityPages[0]?.isPending || items.some((i) => i.id === open));
  const selectedPersonName = person ? items.find((i) => i.person_id === person)?.person_name ?? person.replace(/^human:/, '') : '';

  const capMark = counts?.capped ? '+' : '';

  return (
    <div className="mon-root" data-target="setting:monitor">
      <div className="mon-bar">
        <div className="mon-tabs" role="tablist" aria-label="Monitor views">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'activity'}
            className={`mon-tab${tab === 'activity' ? ' is-active' : ''}`}
            onClick={() => setSearch({ tab: 'activity' })}
          >
            Activity
            {counts ? <span className="mon-tab-n">{counts.activity}{capMark}</span> : null}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'people'}
            className={`mon-tab${tab === 'people' ? ' is-active' : ''}`}
            onClick={() => setSearch({ tab: 'people' })}
          >
            People
            {counts ? <span className="mon-tab-n">{counts.people}</span> : null}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'refusals'}
            className={`mon-tab${tab === 'refusals' ? ' is-active' : ''}`}
            onClick={() => setSearch({ tab: 'refusals' })}
          >
            Refusals
            {counts ? <span className="mon-tab-n">{counts.refusals}{capMark}</span> : null}
          </button>
        </div>

        <Segmented
          label="Range"
          options={RANGES}
          value={range}
          onValueChange={(v) => setSearch({ range: v as MonitorRange })}
        />
      </div>

      {tab === 'activity' ? (
        <>
          <div className="mon-tools">
            <div className="mon-pills" role="group" aria-label="Filter activity">
              <button
                type="button"
                className={`mon-pill${filter === 'all' ? ' is-active' : ''}`}
                onClick={() => setSearch({ filter: 'all', open: undefined })}
              >
                All
              </button>
              <button
                type="button"
                className={`mon-pill${filter === 'issues' ? ' is-active' : ''}`}
                onClick={() => setSearch({ filter: 'issues', open: undefined })}
              >
                Issues{counts ? ` (${counts.issues})` : ''}
              </button>
              <button
                type="button"
                className={`mon-pill${filter === 'refusals' ? ' is-active' : ''}`}
                onClick={() => setSearch({ filter: 'refusals', open: undefined })}
              >
                Refusals
              </button>
            </div>

            {person ? (
              <span className="mon-chip">
                {selectedPersonName}
                <button type="button" aria-label="Clear person filter" onClick={() => setSearch({ person: undefined, open: undefined })}>
                  ×
                </button>
              </span>
            ) : null}

            <div className="mon-tools-right">
              <Select
                label="Agent"
                labelHidden
                look="quiet"
                value={bot || '__all__'}
                options={[{ value: '__all__', label: 'All agents' }, ...botOptions.map((b) => ({ value: b.id, label: b.name }))]}
                onValueChange={(v) => setSearch({ bot: v === '__all__' ? undefined : v, open: undefined })}
              />
              <input
                type="search"
                className="mon-search"
                aria-label="Search monitor activity"
                placeholder="Search queries or people…"
                value={draftQ}
                onChange={(e) => setDraftQ(e.target.value)}
              />
            </div>
          </div>

          <div className="mon-split">
            <div className="mon-card">
              {activityPages[0]?.isPending && items.length === 0 ? (
                <div className="mon-detail">
                  <SkRows rows={5} />
                </div>
              ) : items.length === 0 && activityPages[0]?.isError ? (
                <ReadFault what="Activity" reads={[activityPages[0]]} />
              ) : items.length === 0 ? (
                <Empty title="No matching activity" />
              ) : (
                <>
                  {items.map((it) => {
                    const tone = toneOf(it.status);
                    const on = it.id === selectedId;
                    return (
                      <Fragment key={it.id}>
                        <button
                          type="button"
                          aria-expanded={cards ? on : undefined}
                          className={`mon-row${on ? ' is-selected' : ''}`}
                          onClick={() => setSearch({ open: cards && on ? undefined : it.id })}
                        >
                          <div className="mon-row-top">
                            <div className="mon-actors">
                              <span className="mon-who">{it.person_name}</span>
                              <span className="mon-muted">→</span>
                              <span className="mon-bot">{it.bot_name}</span>
                            </div>
                            <div className="mon-row-meta">
                              {it.status === 'ok' ? (
                                <span className="mon-dot is-ok" title="OK" />
                              ) : (
                                <span className={`mon-tag is-${tone}`}>{it.status_label}</span>
                              )}
                              <Ago at={it.at} />
                            </div>
                          </div>
                          <div className="mon-query">{it.query}</div>
                        </button>
                        {cards && on ? <TracePanel itemId={it.id} /> : null}
                      </Fragment>
                    );
                  })}
                  {nextCursor ? (
                    <div className="mon-more">
                      <Button
                        busy={lastActivity?.isFetching}
                        onClick={() => setCursors((prev) => (prev.includes(nextCursor) ? prev : [...prev, nextCursor]))}
                      >
                        More
                      </Button>
                    </div>
                  ) : null}
                </>
              )}
            </div>

            {traceInList ? null : <TracePanel itemId={selectedId} />}
          </div>
        </>
      ) : null}

      {tab === 'people' ? (
        <div className="mon-card mon-table-wrap">
          {peopleQ.isPending && !peopleQ.data ? (
            <div className="mon-detail">
              <SkRows rows={5} />
            </div>
          ) : faultHides(peopleQ) ? (
            <ReadFault what="People" reads={[peopleQ]} />
          ) : (peopleQ.data?.people.length ?? 0) === 0 ? (
            <Empty title="No person activity in this range" />
          ) : (
            <table className="mon-table">
              <thead>
                <tr>
                  <th>Person</th>
                  <th>Last active</th>
                  <th>Surfaces</th>
                  <th className="is-num">Queries</th>
                  <th className="is-num">Issues</th>
                  <th className="is-num">Refusals</th>
                </tr>
              </thead>
              <tbody>
                {peopleQ.data?.people.map((p) => (
                  <tr
                    key={p.person_id}
                    className="is-click"
                    onClick={() => setSearch({ tab: 'activity', filter: 'all', person: p.person_id, open: undefined })}
                  >
                    <td>
                      {/* its click is the row's; the button is what a keyboard reaches */}
                      <button type="button" className="mon-open mon-who">{p.name}</button>
                    </td>
                    <td className="mon-muted">
                      <Ago at={p.last_active} />
                    </td>
                    <td className="mon-muted">{p.surfaces.join(', ')}</td>
                    <td className="is-num">{p.queries}</td>
                    <td className={`is-num${p.issues ? ' mon-em-bad' : ''}`}>{p.issues}</td>
                    <td className={`is-num${p.refusals ? ' mon-em-soft' : ''}`}>{p.refusals}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ) : null}

      {tab === 'refusals' ? (
        <div className="mon-card mon-table-wrap">
          {counts?.refusals_partial ? (
            <div className="mon-note">
              Showing soft refusals and live queue holds only. Company-wide hard refusals are visible to the owner.
            </div>
          ) : null}
          {refusalsQ.isPending && !refusalsQ.data ? (
            <div className="mon-detail">
              <SkRows rows={5} />
            </div>
          ) : faultHides(refusalsQ) ? (
            <ReadFault what="Refusals" reads={[refusalsQ]} />
          ) : (refusalsQ.data?.refusals.length ?? 0) === 0 ? (
            <Empty title="No refusals in this range" />
          ) : (
            <table className="mon-table">
              <thead>
                <tr>
                  <th>Type</th>
                  <th>What happened</th>
                  <th>Agents</th>
                  <th className="is-num">Count</th>
                  <th>Stuck?</th>
                </tr>
              </thead>
              <tbody>
                {refusalsQ.data?.refusals.map((r) => (
                  <tr
                    key={`${r.kind}:${r.rule}`}
                    className={r.sample_id ? 'is-click' : undefined}
                    onClick={() => {
                      if (!r.sample_id) return;
                      setSearch({ tab: 'activity', filter: 'refusals', person: undefined, open: r.sample_id });
                    }}
                  >
                    <td>
                      <span className={`mon-tag is-${r.kind === 'soft' ? 'soft' : r.kind === 'queue' ? 'warn' : 'bad'}`}>
                        {r.kind === 'soft' ? 'Soft' : r.kind === 'queue' ? 'Queue' : 'Hard'}
                      </span>
                    </td>
                    <td>
                      {r.sample_id ? (
                        <button type="button" className="mon-open mon-strong">{r.description}</button>
                      ) : (
                        <div className="mon-strong">{r.description}</div>
                      )}
                      <div className="mon-mono mon-muted">{r.rule}</div>
                    </td>
                    <td className="mon-muted">
                      <div className="mon-agents">{r.bots.join(', ') || '—'}</div>
                    </td>
                    <td className="is-num mon-strong">{r.count}</td>
                    <td>
                      {r.stuck > 0 ? <span className="mon-tag is-warn">{r.stuck} stuck</span> : <span className="mon-muted">—</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ) : null}
    </div>
  );
}
