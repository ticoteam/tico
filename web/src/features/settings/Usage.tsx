import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { run } from '@/actions';
import type { UsageFigures } from '@/api/schema';
import { Avatar } from '@/kit/Avatar';
import { BarChart, Sparkline } from '@/kit/Chart';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { Popover } from '@/kit/Popover';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { fmtCount } from '@/lib';
import { Dashboard, FiguresStrip, Section, SkRows } from '@/pagekinds';
import { modelName } from '@/features/team/routing';
import { Meter, NO_ACCESS, Verb, dollars, isForbidden, useFaces, usd } from './parts';
import {
  agentUsageWhereQuery,
  usageQuery,
  usageWhereQuery,
  USAGE_FILTERS,
  type UsageRange,
  type UsageRow,
  type UsageWhere,
} from './queries';
import type { UsageSearch } from './routing';
import './settings.css';

/* Usage (kind: Dashboard; pages/8-settings/more.js). Spend: figures, a bar a day, then the money by agent or by model;
   an agent's row opens its tasks and its tokens. The range, the grouping and the opened row are in the address; the
   filter (a team or a model) is the page's own. Limits moved to `/limits` (company.usage.tsx redirects `?view=limits`). */

export type { UsageSearch };

const RANGES: readonly { value: UsageRange; label: string }[] = [
  { value: 'today', label: 'Today' },
  { value: '7d', label: '7 days' },
  { value: '30d', label: '30 days' },
  { value: 'month', label: 'This month' },
];

/** API-equivalent: what the runs would have cost on keys, plan runs included. */
export const spent = (f: Pick<UsageFigures, 'est_cost_usd' | 'subscription_equiv_usd'>) => (f.est_cost_usd ?? 0) + (f.subscription_equiv_usd ?? 0);
const tokens = (f: UsageFigures) => f.input_tokens + f.cached_tokens + f.cache_write_tokens + f.output_tokens;
/** "418M", "5.4B", "8.2M": a decimal only while the number is small (more.js). */
const short = (v: number) => (v >= 10 ? String(Math.round(v)) : String(+v.toFixed(1)));
export const fmtTok = (n: number) => (n >= 1e9 ? `${short(n / 1e9)}B` : n >= 1e6 ? `${short(n / 1e6)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}K` : String(n));

function useWidth(fallback = 640) {
  const ref = useRef<HTMLDivElement>(null);
  const [w, setW] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(([e]) => e && e.contentRect.width > 0 && setW(Math.round(e.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w] as const;
}

const go = (search: UsageSearch) => void run('usage.open', search, { via: 'click' });

function niceMax(v: number) {
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  return Math.ceil(v / p) * p;
}

/** The last answer stays up, dimmed, while another range or filter is read, so the page keeps its place and controls. */
const held = (q: ReturnType<typeof usageWhereQuery>) => ({ ...q, placeholderData: keepPreviousData });

function DayChart({ where }: { where: UsageWhere }) {
  const days = useQuery(held(usageWhereQuery(where, 'day')));
  const [ref, width] = useWidth();
  const rows = days.data?.rows ?? [];
  const points = rows.map((r) => spent(r));
  const max = niceMax(Math.max(0, ...points));
  const every = Math.max(1, Math.ceil(rows.length / 7));
  return (
    <div ref={ref} className="chart-sec">
      {rows.length > 0 && (
        <BarChart
          label="Spend by day"
          points={points}
          width={width}
          max={max}
          ticks={[0, max / 2, max]}
          fmt={dollars}
          xLabels={rows.flatMap((r, i) => (i % every === 0 && r.day ? [[i, new Date(`${r.day}T00:00:00Z`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })] as const] : []))}
        />
      )}
    </div>
  );
}

/** An opened agent: its row, then its tokens and tasks. */
function AgentOpen({ where, bot, row }: { where: UsageWhere; bot: string; row: ReactNode }) {
  const q = useQuery({ ...agentUsageWhereQuery(where, bot), placeholderData: keepPreviousData });
  const u = q.data;
  if (!u?.totals) return <div className="open">{row}</div>;
  const t = u.totals;
  const parts = [
    ['Cache reads', t.cached_tokens],
    ['Cache writes', t.cache_write_tokens],
    ['New input', t.input_tokens],
    ['Output', t.output_tokens],
  ] as const;
  const all = Math.max(1, tokens(t));
  // The share of input read from cache, as the old app and the mock give it (ui/app/usage.ts useCacheRate).
  const input = t.input_tokens + t.cached_tokens + t.cache_write_tokens;
  const cache = input ? t.cached_tokens / input : null;
  return (
    <div className={q.isPlaceholderData ? 'open is-reading' : 'open'}>
      {row}
      <div className="u-sum">
        <span>
          <b>{usd(spent(t))}</b> API-equivalent
        </span>
        <span>
          <b>{fmtCount(t.runs)}</b> runs
        </span>
        <span title="Runs that made no write: they looked and nothing had moved. A reviewer’s approval with no write counts here too.">
          <b>{fmtCount(t.empty_runs)}</b> changed nothing
          {t.empty_runs > 0 && (
            <>
              {' · '}
              <b>{usd(t.empty_usd)}</b>
            </>
          )}
        </span>
        <span title="Runs that resumed a session more than an hour after this agent’s last run on the task ended. Past an hour the provider’s cache has likely expired, so the prompt may be written to it again; the tokens shown are what the runs reported writing. The cost is the whole run.">
          <b>{fmtCount(t.cold_runs)}</b> cold {t.cold_runs === 1 ? 'start' : 'starts'}
          {t.cold_runs > 0 && (
            <>
              {' · '}
              <b>{usd(t.cold_usd)}</b>
              {t.cold_cache_write_tokens > 0 && ` (${fmtTok(t.cold_cache_write_tokens)} tokens re-written)`}
            </>
          )}
        </span>
        <span>
          <b>{fmtTok(tokens(t))}</b> tokens
        </span>
        {cache != null && (
          <span>
            <b>{cache > 0 && cache < 0.005 ? '<1%' : `${Math.round(cache * 100)}%`}</b> from cache
          </span>
        )}
      </div>
      <div className="tokbar" role="img" aria-label="Tokens by kind">
        {parts.map(([k, n], i) => (n > 0 ? <i key={k} className={`tok-${i}`} style={{ width: `${((n / all) * 100).toFixed(1)}%` }} /> : null))}
      </div>
      <div className="tok-key">
        {parts.map(([k, n], i) => (
          <span key={k}>
            <i className={`tok-${i}`} />
            {k} <b>{fmtTok(n)}</b>
          </span>
        ))}
      </div>
      {(u.tasks ?? []).length > 0 && (
        <>
          <div className="row g-utask u-cols" aria-hidden="true">
            <span>Task</span>
            <span>Runs</span>
            <span>Tokens</span>
            <span>Share</span>
            <span>Output</span>
            <span>Spent</span>
          </div>
          {u.tasks.map((r, i) => (
            <div key={r.value ?? i} className="row g-utask" title={r.name ?? ''}>
              <span className="row-title">{r.name ?? r.value}</span>
              <span className="row-fig">{fmtCount(r.runs)}</span>
              <span className="row-fig">{fmtTok(tokens(r))}</span>
              <span className="row-fig">{r.share != null ? `${Math.round(r.share * 100)}%` : ''}</span>
              <span className="row-fig">{fmtTok(r.output_tokens)}</span>
              <span className="row-fig is-strong">{dollars(spent(r))}</span>
            </div>
          ))}
        </>
      )}
    </div>
  );
}

function ByAgent({ search, where }: { search: UsageSearch; where: UsageWhere }) {
  const by = useQuery(held(usageWhereQuery(where, 'bot')));
  const faces = useFaces();
  const rows = [...(by.data?.rows ?? [])].sort((a, b) => spent(b) - spent(a));
  const top = Math.max(1e-9, ...rows.map(spent));
  if (by.isPending || (by.isPlaceholderData && !rows.length)) return <SkRows rows={4} />;
  if (rows.length === 0) return <Empty title="No runs in this range" />;
  const totals = by.data?.totals;
  return (
    <>
      <div className="tbl-head g-use" aria-hidden="true">
        <span />
        <span>Agent</span>
        <span>Model</span>
        <span className="is-num">Runs</span>
        <span className="is-num">Tokens</span>
        <span />
        <span className="is-num">Spent</span>
      </div>
      {rows.map((r) => {
        const slug = r.bot ?? '';
        const who = faces[slug] ?? faces[`bot:${slug}`];
        const name = who?.name ?? r.name ?? slug;
        const isOpen = search.open === slug;
        const row = (
          <Link
            key={slug}
            to="/company/usage"
            search={{ ...search, open: isOpen ? undefined : slug }}
            className="row g-use"
            data-target={`agent:${slug}`}
            aria-expanded={isOpen}
            title={name}
          >
            <Avatar kind="agent" name={name} hue={who?.hue} decorative />
            <span className="row-title">{name}</span>
            <span className="row-cell">{modelName(r.model)}</span>
            <span className="row-fig">{fmtCount(r.runs)}</span>
            <span className="row-fig u-tok">{fmtTok(tokens(r))}</span>
            <Meter pct={(spent(r) / top) * 100} />
            <span className="row-fig is-strong">{dollars(spent(r))}</span>
          </Link>
        );
        return isOpen ? (
          <AgentOpen key={slug} where={where} bot={slug} row={row} />
        ) : (
          row
        );
      })}
      {totals && (
        <div className="row g-use is-total">
          <span />
          <span className="row-title">Total</span>
          <span className="row-cell" />
          <span className="row-fig">{fmtCount(totals.runs)}</span>
          <span className="row-fig u-tok">{fmtTok(tokens(totals))}</span>
          <span />
          <span className="row-fig is-strong">{dollars(spent(totals))}</span>
        </div>
      )}
    </>
  );
}

function ByModel({ where }: { where: UsageWhere }) {
  const by = useQuery(held(usageWhereQuery(where, 'model')));
  const rows: UsageRow[] = [...(by.data?.rows ?? [])].sort((a, b) => spent(b) - spent(a));
  const top = Math.max(1e-9, ...rows.map(spent));
  if (by.isPending || (by.isPlaceholderData && !rows.length)) return <SkRows rows={4} />;
  if (rows.length === 0) return <Empty title="No runs in this range" />;
  return (
    <>
      <div className="tbl-head g-mod" aria-hidden="true">
        <span>Model</span>
        <span />
        <span className="is-num">Runs</span>
        <span className="is-num">Tokens</span>
        <span />
        <span className="is-num">Spent</span>
      </div>
      {rows.map((r, i) => (
        <div key={r.value ?? i} className="row g-mod" title={r.value ?? r.name ?? undefined}>
          <span className="row-title">{modelName(r.name ?? r.value) || 'Unknown'}</span>
          <span className="row-cell" />
          <span className="row-fig">{fmtCount(r.runs)}</span>
          <span className="row-fig u-tok">{fmtTok(tokens(r))}</span>
          <Meter pct={(spent(r) / top) * 100} />
          <span className="row-fig is-strong">{dollars(spent(r))}</span>
        </div>
      ))}
    </>
  );
}

const FILTER_LABEL: Record<(typeof USAGE_FILTERS)[number], string> = { department: 'Team', model: 'Model' };

/** The filter icon's card: a team or a model (ui/app/usage.ts useFilterMenu, cut down to these two). */
function UsageFilter({
  range,
  group,
  filter,
  onChange,
}: {
  range: UsageRange;
  group: 'bot' | 'model';
  filter: Record<string, string>;
  onChange: (f: Record<string, string>) => void;
}) {
  const [open, setOpen] = useState(false);
  const choices = useQuery({ ...usageQuery(range, group), select: (data) => data.choices, enabled: open });
  const on = USAGE_FILTERS.filter((k) => filter[k]).length;
  const c = choices.data;
  const values = (k: (typeof USAGE_FILTERS)[number]) => {
    const got = k === 'department' ? (c?.departments ?? []) : (c?.dimensions[k] ?? []);
    return [...new Set([...got, ...(filter[k] ? [filter[k]] : [])])].filter(Boolean).sort();
  };
  const label = (k: string, v: string) => c?.labels[k]?.[v] ?? (v === '__unknown__' ? 'Not recorded' : k === 'model' ? modelName(v) : v);
  return (
    <Popover
      trigger={<IconButton icon="filter" label={on ? `Filter, ${on} on` : 'Filter'} on={on > 0 || undefined} quiet />}
      className="u-filter"
      label="Filter usage"
      open={open}
      onOpenChange={setOpen}
      align="end"
    >
      <div className="set-add">
        {USAGE_FILTERS.map((k) => (
          <Select
            key={k}
            label={FILTER_LABEL[k]}
            look="field"
            value={filter[k] ?? ''}
            options={[{ value: '', label: 'All' }, ...values(k).map((v) => ({ value: v, label: label(k, v) }))]}
            onValueChange={(v) => onChange({ ...filter, [k]: v })}
          />
        ))}
        {on > 0 && <Verb onClick={() => onChange({})}>Reset</Verb>}
      </div>
    </Popover>
  );
}

export function UsagePage({ search }: { search: UsageSearch }) {
  const range = search.range ?? '7d';
  const group = search.by === 'model' ? 'model' : 'bot';
  const [filter, setFilter] = useState<Record<string, string>>({});
  const where: UsageWhere = { range, filter };
  const main = useQuery(held(usageWhereQuery(where, group)));
  const days = useQuery(held(usageWhereQuery(where, 'day')));
  // another grouping adds up to the same totals: those already read under the other one are current
  const other = useQuery({ ...usageWhereQuery(where, group === 'bot' ? 'model' : 'bot'), enabled: false });
  const same = main.isPlaceholderData ? other.data?.totals : main.data?.totals;
  const t = same ?? main.data?.totals;
  const reading = days.isPlaceholderData || (main.isPlaceholderData && !same);
  const spark = (days.data?.rows ?? []).map(spent);
  return (
    <Dashboard
      title="Usage"
      path="/company/usage"
      className={reading ? 'set-page usage-page is-reading' : 'set-page usage-page'}
      state={main.isPending ? 'loading' : isForbidden(main.error) ? 'no-access' : main.isError ? 'fault' : undefined}
      noAccess={NO_ACCESS}
      reads={[main]}
      figures={
        <>
          <div className="u-tools">
            <Segmented label="Range" options={RANGES} value={range} onValueChange={(r) => go({ ...search, range: r, open: undefined })} />
            <span className="grow" />
            <UsageFilter range={range} group={group} filter={filter} onChange={setFilter} />
          </div>
          {t && (
            <FiguresStrip
              label="Usage"
              figures={[
                { label: 'API-equivalent', value: usd(spent(t)), spark: spark.length > 1 ? <Sparkline points={spark} label="Spend by day" /> : undefined },
                { label: 'Tokens', value: fmtTok(tokens(t)) },
                { label: 'Runs', value: t.runs.toLocaleString('en-US') },
              ]}
            />
          )}
        </>
      }
      chart={
        // no runs: nothing to draw, and By agent says so
        t?.runs !== 0 && (
          <Section name="By day" target="setting:usage-days">
            <DayChart where={where} />
          </Section>
        )
      }
      widgets={
        <Section
          name={search.by === 'model' ? 'By model' : 'By agent'}
          actions={
            <Segmented
              label="Group by"
              options={[
                { value: 'agent', label: 'Agent' },
                { value: 'model', label: 'Model' },
              ]}
              value={search.by === 'model' ? 'model' : 'agent'}
              onValueChange={(b) => go({ ...search, by: b === 'model' ? 'model' : undefined, open: undefined })}
            />
          }
        >
          {search.by === 'model' ? <ByModel where={where} /> : <ByAgent search={search} where={where} />}
        </Section>
      }
    />
  );
}
