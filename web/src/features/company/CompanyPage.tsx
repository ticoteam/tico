import { useMutation, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, type ReactNode } from 'react';
import { useAction } from '@/actions';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { fmtCount } from '@/lib';
import { Dashboard, PageMore, ReadFault, SidePanel } from '@/pagekinds';
import { readPref, writePref } from '@/prefs';
import { Face, Go, NameOf, PanelLink, usd } from './parts';
import { floorQuery, loadMoreStageTasks, revenueQuery, spendQuery, stageTasksQuery, type Pipeline, type Stage } from './queries';
import './company.css';
import { useNeedsYou, waitsOnMe } from '@/features/tasks/routing';

/* Company (pages/3-company/company.js companyPage): a Dashboard, Floor variant. No title (the trail names it): its
   figures on one line at the head, each from its own area and linking to its page; then every live pipeline, two to a
   row, every stage a pile of its tasks.
   A stage opens its tasks in a panel (`?panel=stage:<pipeline>:<stage>`). */

export interface CompanySearch {
  panel?: string;
}

const CAP = 7;
/** Keeps a figure's line its height while it reads. */
const NBSP = '\u00a0';

export function CompanyPage({ search }: { search: CompanySearch }) {
  const { data: floor } = useSuspenseQuery(floorQuery);
  const navigate = useNavigate();
  // a phone draws each pipeline on one line, a computer the whole track
  const cards = useCards();
  const open = parseStage(search.panel);
  const close = () => void navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, panel: undefined }) as never });
  // Set up (setup.open): Tico's sheet on the first run while it is owed, else Tico takes the setup over in its chat.
  const setup = useAction('setup.open', {});
  const pipelines = floor.pipelines;
  const active = pipelines.filter((p) => openOf(p) > 0);
  const idle = pipelines.filter((p) => openOf(p) === 0);
  const pipeline = open && pipelines.find((p) => p.id === open.pipeline);
  const stage = pipeline && pipeline.stages.find((s) => s.id === open.stage);
  const at = (p: Pipeline) => (open?.pipeline === p.id ? open.stage : null);
  return (
    <Dashboard
      title="Overview"
      path="/company"
      className="co co-floor"
      keepHead
      after={<CompanyFigures pipelines={pipelines} />}
      more={
        setup.can && (
          <PageMore target="company:more">
            <MenuItem label="Set up" onSelect={() => void setup.run()} />
          </PageMore>
        )
      }
      state={pipelines.length ? 'ready' : 'empty'}
      empty={{
        title: 'Nothing is running yet',
        action: setup.can && (
          <Button onClick={() => setup.run()} data-target="company:setup">
            Set up
          </Button>
        ),
      }}
      chart={
        <div className="floor">
          {cards ? (
            <div className="pls">{pipelines.map((p) => <PipeLine key={p.id} pipe={p} open={at(p)} />)}</div>
          ) : (
            <>
              {active.length > 0 && <div className="pipes">{active.map((p) => <Pipe key={p.id} pipe={p} open={at(p)} />)}</div>}
              {idle.length > 0 && <div className="pipes">{idle.map((p) => <Pipe key={p.id} pipe={p} open={at(p)} idle />)}</div>}
            </>
          )}
        </div>
      }
      panel={pipeline && stage && <StagePanel key={search.panel} pipeline={pipeline} stage={stage} onClose={close} />}
    />
  );
}

function parseStage(panel: string | undefined) {
  const [, pipeline, stage] = panel?.match(/^stage:([^:]+):(.+)$/) ?? [];
  return pipeline && stage ? { pipeline, stage } : null;
}

const openOf = (p: Pipeline) => p.stages.reduce((n, s) => n + s.count, 0);
const waitsOf = (p: Pipeline) => p.stages.reduce((n, s) => n + s.needs_you, 0);
const waitWords = (n: number) => `${n} ${n === 1 ? 'waits' : 'wait'} on you`;

/** Whether a figure has its place in the line. One still reading has it unless this device was last refused it (Finance
    off, or not theirs to read), so the others do not move when the answer is no again. */
function useFigurePlace(name: string, read: unknown, there: boolean, reads: boolean): boolean {
  const key = `company-figure-${name}.v1`;
  const known = read !== undefined;
  useEffect(() => {
    if (known && there !== readPref(key, true)) writePref(key, there);
  }, [key, known, there]);
  return reads ? readPref(key, true) : there;
}

/** The figures: Revenue and Agent spend from their own areas, Open tasks and Waits on you summed from the floor. One
    still reading holds its place with no value, so the others do not move over; one refused or not there is left out. */
function CompanyFigures({ pipelines }: { pipelines: readonly Pipeline[] }) {
  const { data: revenue, isPending: revenueReads } = useQuery(revenueQuery);
  const { data: spend, isPending: spendReads } = useQuery(spendQuery);
  const hasRevenue = useFigurePlace('revenue', revenue, typeof revenue?.value === 'number', revenueReads);
  const hasSpend = useFigurePlace('spend', spend, !!spend, spendReads);
  const figures: { label: string; value: string; zero: boolean; dot?: boolean; sub: string; to: string; target: string }[] = [];
  if (hasRevenue) {
    const v = typeof revenue?.value !== 'number' ? null : revenue.unit === 'minor' ? revenue.value / 100 : revenue.value;
    figures.push({ label: 'Revenue', value: v == null ? NBSP : usd(v), zero: v != null && Math.round(v) === 0, sub: 'this week', to: '/company/finance', target: 'figure:revenue' });
  }
  if (hasSpend) {
    const v = spend ? (spend.totals.est_cost_usd ?? 0) : null;
    figures.push({ label: 'Agent spend', value: v == null ? NBSP : usd(v), zero: v != null && Math.round(v) === 0, sub: '30 days', to: '/company/usage', target: 'figure:spend' });
  }
  if (pipelines.length) {
    const open = pipelines.reduce((n, p) => n + openOf(p), 0);
    const waits = pipelines.reduce((n, p) => n + waitsOf(p), 0);
    const moved = pipelines.reduce((m, p) => ({ in: m.in + p.in.day, out: m.out + p.out.day }), { in: 0, out: 0 });
    const where = pipelines.filter((p) => waitsOf(p) > 0).map((p) => p.name);
    figures.push({ label: 'Open tasks', value: fmtCount(open), zero: open === 0, sub: `${fmtCount(moved.in)} in, ${fmtCount(moved.out)} out a day`, to: '/tasks', target: 'figure:open' });
    figures.push({
      label: 'Waits on you',
      value: fmtCount(waits),
      zero: waits === 0,
      dot: waits > 0,
      sub: where.length > 2 ? `in ${where.length} pipelines` : where.length ? `in ${where.join(', ')}` : '',
      to: '/needs-you',
      target: 'figure:waits',
    });
  }
  if (!figures.length) return null;
  return (
    <div className="co-figs" role="group" aria-label="Company figures">
      {figures.map((f) => (
        <Go key={f.label} to={f.to} className="co-fig" data-target={f.target}>
          <span className="co-fig-l">{f.label}</span>
          <b className={f.zero ? 'co-fig-v is-zero' : 'co-fig-v'}>
            {f.dot && <FlowMark size={10} />}
            {f.value}
          </b>
          <span className="co-fig-sub">{f.sub}</span>
        </Go>
      ))}
    </div>
  );
}

/** A pipeline's head: its name (opens it in Tasks), how much is open, what waits on you, its rate. */
function PipeHead({ pipe, rate }: { pipe: Pipeline; rate: ReactNode }) {
  const open = openOf(pipe);
  const first = pipe.stages.find((s) => s.needs_you > 0);
  return (
    <div className="pipe-hd">
      <Go to={`/tasks/${encodeURIComponent(pipe.id)}`} className="pipe-name" title={pipe.name}>
        {pipe.name}
      </Go>
      {open > 0 && <span className="pipe-n">{fmtCount(open)} open</span>}
      <span className="grow" />
      {first && (
        <PanelLink panel={`stage:${pipe.id}:${first.id}`} className="pipe-wait" data-target={`waits:${pipe.id}`}>
          <FlowMark size={7} />
          {waitWords(waitsOf(pipe))}
        </PanelLink>
      )}
      {rate}
    </div>
  );
}

const stageClass = (st: Stage, open: string | null, base: string) =>
  [base, st.count ? '' : 'is-zero', st.needs_you ? 'needs' : '', st.id === open ? 'is-open' : ''].filter(Boolean).join(' ');
const stageLabel = (st: Stage) => `${st.name}: ${st.count}${st.needs_you ? ', waits on you' : ''}`;

/** The tasks a pipeline moves in a day: in, else out; nothing when nothing moves. */
function rateOf(pipe: Pipeline) {
  if (pipe.in.day > 0) return { n: pipe.in.day, title: 'In a day' };
  if (pipe.out.day > 0) return { n: pipe.out.day, title: 'Out a day' };
  return null;
}

/** A pipeline: its head, then its stages on a track, each a pile of its tasks with the count over it, and the ones
    that wait on you counted beside it. Idle pipelines draw short without pile room. */
function Pipe({ pipe, open, idle }: { pipe: Pipeline; open: string | null; idle?: boolean }) {
  const rate = rateOf(pipe);
  return (
    <div className={idle ? 'pipe is-idle' : 'pipe'}>
      <PipeHead pipe={pipe} rate={rate && <span className="rate" title={rate.title}>{fmtCount(rate.n)}/day</span>} />
      <div className="line">
        {pipe.stages.map((st) => (
          <PanelLink key={st.id} panel={`stage:${pipe.id}:${st.id}`} className={stageClass(st, open, 'st')} aria-label={stageLabel(st)} title={`${st.name}: ${st.count}`} data-target={`stage:${st.id}`}>
            <span className={st.count > CAP ? 'pile is-capped' : 'pile'} aria-hidden="true">
              {st.count > 0 && (
                <>
                  {Array.from({ length: Math.min(st.count, CAP) }, (_, i) => (
                    <i key={i} />
                  ))}
                  <span className="pile-n">{st.count}</span>
                </>
              )}
            </span>
            <span className="node" />
            <span className="st-name">{st.name}</span>
            {st.needs_you > 0 && (
              <span className="st-wait">
                <FlowMark size={7} />
                {st.needs_you}
              </span>
            )}
          </PanelLink>
        ))}
      </div>
    </div>
  );
}

/** A pipeline on a phone, on one line: its name (which opens it in Tasks), then a bubble a stage holding its count, a
    small ring for an empty one, an amber ring where something waits on you. No stage names; a bubble opens its stage. */
function PipeLine({ pipe, open }: { pipe: Pipeline; open: string | null }) {
  return (
    <div className="pl">
      <Go to={`/tasks/${encodeURIComponent(pipe.id)}`} className="pl-name" title={pipe.name}>
        {pipe.name}
      </Go>
      <div className="pl-track">
        {pipe.stages.map((st) => (
          <PanelLink key={st.id} panel={`stage:${pipe.id}:${st.id}`} className={stageClass(st, open, 'pl-st')} aria-label={stageLabel(st)} title={`${st.name}: ${st.count}`} data-target={`stage:${st.id}`}>
            <span className="pl-n">{st.count > 0 ? st.count : ''}</span>
          </PanelLink>
        ))}
      </div>
    </div>
  );
}

/** A stage, opened: every open task in it, the ones that wait on you first. */
function StagePanel({ pipeline, stage, onClose }: { pipeline: Pipeline; stage: Stage; onClose: () => void }) {
  const tasks = useQuery(stageTasksQuery(pipeline.id, stage.id));
  const more = useMutation({ mutationFn: (after: string) => loadMoreStageTasks(pipeline.id, stage.id, after) });
  const next = tasks.data?.next_after;
  // the Dot's one meaning: Needs you names the task, a paused agent's too, as the stage's own count reads Needs you
  // (backend/company_floor.py)
  const needs = useNeedsYou();
  const mine = (t: { id: string }) => waitsOnMe(t, needs);
  const list = [...(tasks.data?.tasks ?? [])].sort((a, b) => Number(mine(b)) - Number(mine(a)));
  // The stage's owner (old company-floor.ts cfCardHead): the one holding the most tasks, and how many more there are.
  const lead = [...stage.owners].sort((a, b) => b.count - a.count)[0];
  return (
    <SidePanel
      title={stage.name}
      target={`stage:${stage.id}`}
      onClose={onClose}
      foot={
        <Go to={`/tasks/${encodeURIComponent(pipeline.id)}`} className="btn">
          Open in Tasks
        </Go>
      }
    >
      <section className="rail-sec">
        <div className="fact">
          <span>Pipeline</span>
          <span className="fact-v">{pipeline.name}</span>
        </div>
        {lead && (
          <div className="fact">
            <span>Owner</span>
            <span className="fact-v">
              <Face id={lead.actor} size={16} />
              <NameOf id={lead.actor} />
              {stage.owners.length > 1 && ` +${stage.owners.length - 1}`}
            </span>
          </div>
        )}
        {stage.needs_you > 0 && (
          <div className="fact">
            <span>Waits on you</span>
            <span className="fact-v">
              <FlowMark size={12} />
              {stage.needs_you}
            </span>
          </div>
        )}
      </section>
      <section className="rail-sec" aria-label="Tasks">
        {tasks.isError && (
          <p className="pt-none">
            <ReadFault what="Tasks" reads={[tasks]} inline />
          </p>
        )}
        {list.map((t) => (
          <Go key={t.id} to={t.number != null ? `/tasks/${encodeURIComponent(pipeline.id)}/${t.number}` : `/task/${encodeURIComponent(t.id)}`} className="pt" data-target={`task:${t.number ?? t.id}`}>
            <span className="pt-mark">{mine(t) && <FlowMark size={10} />}</span>
            <span className="pt-title">{t.title}</span>
            {t.stage_since ? <Ago at={t.stage_since} className="row-age" /> : <span className="row-age" />}
          </Go>
        ))}
        {next && (
          <Button variant="quiet" busy={more.isPending} onClick={() => more.mutate(next)}>
            {more.isError ? 'Try again' : 'Load more'}
          </Button>
        )}
      </section>
    </SidePanel>
  );
}
