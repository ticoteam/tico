import { useMutation, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useAction } from '@/actions';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { fmtAge } from '@/lib';
import { Dashboard, PageMore, ReadFault, SidePanel } from '@/pagekinds';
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
  const pipeline = open && pipelines.find((p) => p.id === open.pipeline);
  const stage = pipeline && pipeline.stages.find((s) => s.id === open.stage);
  return (
    <Dashboard
      title="Company"
      path="/company"
      className="co co-floor"
      after={<CompanyFigures />}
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
          <div className={cards ? 'pls' : 'pipes'}>
            {pipelines.map((p) => {
              const at = open?.pipeline === p.id ? open.stage : null;
              return cards ? <PipeLine key={p.id} pipe={p} open={at} /> : <Pipe key={p.id} pipe={p} open={at} />;
            })}
          </div>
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

/** The mock's figures, each read from its own area and opening that area's page: Revenue and Agent spend, on one quiet
    line at the head. A zero is drawn faint. One a person may not read is left out; Orders and First reply are left out
    until the server has them. */
function CompanyFigures() {
  const revenue = useQuery(revenueQuery).data;
  const spend = useQuery(spendQuery).data;
  const figures: { label: string; value: number; sub: string; to: string; target: string }[] = [];
  if (typeof revenue?.value === 'number')
    figures.push({ label: 'Revenue', value: revenue.unit === 'minor' ? revenue.value / 100 : revenue.value, sub: 'this week', to: '/company/finance', target: 'figure:revenue' });
  if (spend) figures.push({ label: 'Agent spend', value: spend.totals.est_cost_usd ?? 0, sub: '30 days', to: '/company/usage', target: 'figure:spend' });
  if (!figures.length) return null;
  return (
    <div className="co-figs" role="group" aria-label="Company figures">
      {figures.map((f) => (
        <span key={f.label} className="co-fig" data-target={f.target}>
          {f.label}
          <Go to={f.to} className={Math.round(f.value) === 0 ? 'co-fig-v is-zero' : 'co-fig-v'}>
            {usd(f.value)}
          </Go>
          <span className="co-fig-sub">{f.sub}</span>
        </span>
      ))}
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

/** A pipeline: its name and rate on one line, then its stages on a track, each a pile of its tasks with the count over
    it, and the ones that wait on you counted in amber beside it. */
function Pipe({ pipe, open }: { pipe: Pipeline; open: string | null }) {
  const rate = rateOf(pipe);
  return (
    <div className="pipe">
      <div className="pipe-hd">
        <span className="pipe-name" title={pipe.name}>
          {pipe.name}
        </span>
        {rate && (
          <span className="rate" title={rate.title}>
            {rate.n}/day
          </span>
        )}
      </div>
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
            <span className="row-age">{t.stage_since ? fmtAge(t.stage_since) : ''}</span>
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
