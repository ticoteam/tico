import { useInfiniteQuery, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useState, type ReactNode } from 'react';
import { useAction } from '@/actions';
import { ApiError } from '@/api/client';
import { meQuery, pageOwnersQuery, queryClient, useActors, type Actor, type PageOwnerRow } from '@/data';
import { useFollow } from '@/live/follow';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { Icon, type IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { fmtMoney } from '@/lib';
import { FiguresStrip, PageMore, Record as RecordPage, Section } from '@/pagekinds';
import { questionLine } from '@/features/task/exports';
import { flowQuery, pipelinesQuery, useNeedsYou, type FlowItem } from '@/features/tasks/routing';
import type { Tab } from './actions';
import { ComputerPage } from './ComputerPage';
import { bareId, historyOf, managedPipelines, modelLine, ownedStages, runFigures, startOfWeek, teamOf, type HistLine } from './model';
import { ModelPicker } from './ModelPicker';
import { PaidBy } from './PaidBy';
import { ReposSection } from './Repos';
import { LIVE_PAGES, PinnedItem, pinsOf, pinShows, sidebarOf, Sized } from './Sidebar';
import { CopiesSection, CopyFacts, CopyPick, useCanMakeCopy } from './Copies';
import { ArchiveDialog, CredentialDialog, WorksForDialog } from './dialogs';
import { FilesSection } from './Files';
import { LastRun } from './LastRun';
import { DecisionsSection, DreamSection } from './Learnings';
import { AddToolDialog, ToolsSection } from './Tools';
import { AllTasks, EditDialog, Foot, Fold, OwnRow, OwnRows, PickLine, waitsOn } from './parts';
import {
  agentFilesQuery,
  agentMediaQuery,
  agentQuery,
  agentsQuery,
  agentToolsQuery,
  agentWakeRulesQuery,
  changesQuery,
  computersQuery,
  doneTasksQuery,
  dreamQuery,
  groupsQuery,
  instructionsQuery,
  latestUpdateQuery,
  lastStopQuery,
  learnedQuery,
  modelsQuery,
  openTasksQuery,
  othersPage,
  othersQuery,
  pauseQuery,
  removeAgentWakeRule,
  rulesQuery,
  runsQuery,
  readable,
  saveAgentWakeRule,
  toolRows,
  refused,
  showsPins,
  sidebarPinsQuery,
  taskTabsQuery,
  type AgentRow,
  type AgentTriggerItem,
  type OwnTask,
  type RuleLine,
  type WakeRuleItem,
} from './queries';

export interface AgentPageProps {
  actor: Actor;
  tab?: Tab;
}

/**
 * An agent's own page: one column beside its chat (mates.js col). Its widgets; the gear turns it to Settings; the
 * instructions and its computer are one step in from there.
 */
export function AgentPage({ actor, tab }: AgentPageProps) {
  const slug = actor.slug ?? actor.id.slice(4);
  const path = `/team/${encodeURIComponent(slug)}`;
  useFollow({ party: actor.id });
  const roster = useQuery(agentsQuery);
  const row = roster.data?.find((r) => r.slug === slug);
  const { data: models } = useQuery(modelsQuery);
  const { data: paused } = useQuery(pauseQuery(slug));

  if (tab === 'computer' || tab === 'screen') return <ComputerPage agent={row} actor={actor} base={path} tab={tab} />;

  const settings = tab === 'settings' || tab === 'instructions' || tab === 'model';
  const sub = row ? modelLine(row, models?.models) : '';
  return (
    <AgentHead actor={actor} slug={slug} path={path} row={row} sub={sub} settings={settings} paused={paused?.state === 'paused'}>
      {(head) =>
        tab === 'instructions' ? (
          <Instructions slug={slug} path={path} head={head} manage={row?.can_manage !== false} />
        ) : settings ? (
          <AgentSettings slug={slug} actor={actor} row={row} path={path} head={head} pick={tab === 'model'} />
        ) : (
          <Widgets slug={slug} actor={actor} head={head} />
        )
      }
    </AgentHead>
  );
}

/** "Tue, Nov 17, 4:20 PM" (rules.md dates). */
const stamp = (iso: string) =>
  new Date(iso).toLocaleString('en-US', { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });

/** Enrich a Waits on you row from Needs you: prefer its specific `about` (e.g. "Email to Dana Price" or "Send email: …")
    or ask line over a generic inbox task title, keeping the task's title as a quiet subtitle when they differ. */
function waitsRowCopy(taskTitle: string | null | undefined, item: FlowItem | undefined): { title?: string; sub?: string } {
  const raw = (taskTitle ?? '').trim();
  if (!item) return {};
  const about = item.about?.trim() || item.entries?.[0]?.about?.trim() || '';
  if (about && about !== raw) return { title: about, sub: raw || undefined };
  const line = questionLine(item.ask?.line || item.entries?.[0]?.line || item.reason || '').trim();
  if (line && line !== raw) return { title: line, sub: raw || undefined };
  return {};
}

interface Head {
  title: string;
  path: string;
  lead: ReactNode;
  after: ReactNode;
  actions: ReactNode;
  more: ReactNode;
  className: string;
  size: 'large';
  onRename?: (name: string) => void;
}

/** The column's head: face, name, its model line, then the gear and More. */
function AgentHead({
  actor,
  slug,
  path,
  row,
  sub,
  settings,
  paused,
  children,
}: {
  actor: Actor;
  slug: string;
  path: string;
  row: AgentRow | undefined;
  sub: string;
  settings: boolean;
  paused: boolean;
  children: (head: Head) => ReactNode;
}) {
  const open = useAction('team.open');
  const pause = useAction('agents.pause');
  const resume = useAction('agents.resume');
  const dream = useAction('agents.dream');
  const rename = useAction('agents.rename');
  const [archiving, setArchiving] = useState(false);
  const [addingTool, setAddingTool] = useState(false);
  const [stopOpen, setStopOpen] = useState(false);
  const [copying, setCopying] = useState(false);
  const canCopy = useCanMakeCopy(slug);
  const { data: stop } = useQuery(lastStopQuery(slug));
  const { data: pipelines } = useQuery(pipelinesQuery);
  const owns = ownedStages(pipelines ?? [], actor.id, slug);
  const manages = managedPipelines(pipelines ?? [], actor.id, slug);
  const head: Head = {
    title: actor.name,
    path,
    className: 'rec is-col',
    size: 'large',
    onRename: row?.can_manage === false ? undefined : (name) => void rename.run({ slug, name }),
    lead: <Avatar kind="agent" name={actor.name} hue={actor.hue} live={actor.working} size={36} />,
    // The pick and the marks stand beside the name; the model is the one quiet line under it (t-bot).
    after: (
      <>
        <span className="col-marks">
          <CopyPick slug={slug} botId={row?.id ?? bareId(actor.id)} making={copying} onMaking={setCopying} />
          {paused && <Pill flag>Paused</Pill>}
          <LastRun slug={slug} actor={actor} manage={row?.can_manage !== false} open={stopOpen} onOpenChange={setStopOpen} />
        </span>
        {sub && <p className="col-sub">{sub}</p>}
        {(owns.length > 0 || manages.length > 0) && (
          <div className="col-links">
            {owns.map((o) => (
              <Link key={`${o.pipelineId}:${o.stageId}`} className="col-link" href={`/tasks/${encodeURIComponent(o.pipelineId)}?panel=${encodeURIComponent(`stage:${o.stageId}`)}`}>
                {`Owns: ${o.stageName} in ${o.pipelineName}`}
              </Link>
            ))}
            {manages.map((p) => (
              <Link key={p.id} className="col-link" href={`/tasks/${encodeURIComponent(p.id)}?panel=pipeline`}>
                {`Manages: ${p.name}`}
              </Link>
            ))}
          </div>
        )}
      </>
    ),
    actions: (
      <IconButton
        icon="gear"
        label="Settings"
        data-phone
        on={settings}
        aria-pressed={settings}
        onClick={() => open.run({ who: slug, ...(settings ? {} : { tab: 'settings' }) })}
      />
    ),
    more: (
      <>
        <PageMore>
          {paused ? (
            <MenuItem label="Resume" icon="play" onSelect={() => void resume.run({ slug })} />
          ) : (
            <MenuItem label="Pause" icon="pause" onSelect={() => void pause.run({ slug })} />
          )}
          <MenuItem label="Dream" icon="asleep" onSelect={() => void dream.run({ slug })} />
          {stop && <MenuItem label="Last run" icon="clock" onSelect={() => setStopOpen(true)} />}
          {row?.can_manage !== false && !settings && <MenuItem label="Add tool" icon="plus" onSelect={() => setAddingTool(true)} />}
          {canCopy && <MenuItem label="Make my copy" icon="plus" onSelect={() => setCopying(true)} />}
          <MenuRule />
          <MenuItem label={`Archive ${actor.name}`} icon="archive" disabled={row?.can_manage === false} onSelect={() => setArchiving(true)} />
        </PageMore>
        {archiving && <ArchiveDialog open onOpenChange={setArchiving} slug={slug} name={actor.name} row={row} />}
        {addingTool && <AddToolDialog slug={slug} name={actor.name} onClose={() => setAddingTool(false)} />}
      </>
    ),
  };
  return children(head);
}

/* ---------------------------------------------------------------- assigned to others */

/** What it asked others to do (the fixed Assigned to others tab), 200 at a time: "N more" reads the next page. */
function OthersSection({ slug, needs }: { slug: string; needs: ReadonlySet<string> | undefined }) {
  const q = useQuery(othersQuery(slug));
  const [later, setLater] = useState<{ rows: OwnTask[]; next: string | null } | null>(null);
  const [reading, setReading] = useState(false);
  const first = q.data?.tasks ?? [];
  const seen = new Set(first.map((t) => t.id));
  const rows = [...first, ...(later?.rows ?? []).filter((t) => !seen.has(t.id))];
  const next = later ? later.next : (q.data?.next ?? null);
  const more = (q.data?.count ?? 0) - rows.length;
  const readMore = async () => {
    if (!next) return;
    setReading(true);
    try {
      const page = await othersPage(slug, next);
      setLater((cur) => ({ rows: [...(cur?.rows ?? []), ...page.tasks], next: page.next }));
    } catch {
      toast({ text: "Couldn't read more", kind: 'failed' });
    } finally {
      setReading(false);
    }
  };
  return (
    <Section name="Assigned to others" count={q.data?.count}>
      <OwnRows tasks={rows} needs={needs} label="Assigned to others" list={`rows:${slug}:others`} onEnd={next && !reading ? () => void readMore() : undefined} />
      {more > 0 && (
        <div className="stage-fold">
          <span className="fold-label">Earlier</span>
          {next ? (
            <button type="button" disabled={reading} onClick={() => void readMore()}>
              {more} more
            </button>
          ) : (
            <span>{more} more</span>
          )}
        </div>
      )}
    </Section>
  );
}

/* ---------------------------------------------------------------- widgets */

function Widgets({ slug, actor, head }: { slug: string; actor: Actor; head: Head }) {
  const { data: me } = useQuery(meQuery);
  const actors = useActors();
  const [since] = useState(() => startOfWeek(new Date()).toISOString());
  const { data: open } = useSuspenseQuery(openTasksQuery(actor.id));
  const done = useQuery(doneTasksQuery(actor.id, since));
  const runs = useQuery(runsQuery(slug));
  const update = useQuery(latestUpdateQuery(slug));
  const detail = useQuery(agentQuery(slug));
  const dream = useQuery(dreamQuery(slug));
  // Made recently shows once either read has something: its pictures and videos (a short read) never wait on its files.
  const files = useInfiniteQuery(agentFilesQuery(slug));
  const made = useQuery(agentMediaQuery(slug));
  const fileN = (files.data?.pages[0]?.files?.length ?? 0) + (made.data?.files?.length ?? 0);
  const toolN = toolRows(readable(useInfiniteQuery(agentToolsQuery(slug)))).length;
  const manage = useQuery(agentsQuery).data?.find((r) => r.slug === slug)?.can_manage !== false;
  // Its sidebar in the order it keeps (the loader reads it with its tasks); its pages and cards only when it has some.
  const layout = useQuery(taskTabsQuery(slug)); // the loader starts it, never waits for it
  const widgets = sidebarOf(readable(layout)?.widgets); // refused: the defaults
  const pinned = showsPins(widgets);
  const pins = useQuery({ ...sidebarPinsQuery(slug), enabled: pinned });
  const pinOf = new Map(pinsOf(pins).map((p) => [p.item, p]));
  const shown = widgets.filter((w) => !w.hidden);
  const shownPins = shown.filter((w) => pinShows(pinOf.get(w.id)));
  // The first few pinned pages are live previews; the rest their rows, so a long sidebar reads no more pages at once.
  const livePages = new Set(shownPins.filter((w) => w.id.startsWith('page:')).slice(0, LIVE_PAGES).map((w) => w.id));

  const tasks = open.tasks;
  const nowId = detail.data?.status?.task_id;
  const working = actor.working ? tasks.filter((t) => t.id === nowId) : [];
  const mine = tasks.filter((t) => !working.includes(t));
  const needs = useNeedsYou();
  const waits = mine.filter((t) => waitsOn(t, needs));
  const flow = useQuery({ ...flowQuery, enabled: waits.length > 0 }).data;
  const flowById = new Map((flow?.items ?? []).map((it) => [it.id, it]));
  // Stuck on someone else (ui bot-tasks blocked): who it waits on is the row's note.
  const waiting = mine.filter((t) => !waitsOn(t, needs) && t.turn?.state === 'person' && !!t.turn.who && t.turn.who !== me?.id);
  const rest = mine.filter((t) => !waits.includes(t) && !waiting.includes(t));
  const nameOf = (id: string) => actors.find((a) => a.id === id)?.name ?? 'someone';
  const { turns, spend } = runFigures(runs.data ?? [], new Date());
  const lines = (update.data?.body ?? '')
    .split('\n')
    .map((l) => l.replace(/^\s*[-*•]\s+/, '').trim())
    .filter(Boolean);
  const doneN = done.data?.tasks.length ?? 0;
  // Assigned to others shows only when it has some; the page says Nothing yet only once that read has come.
  const others = useQuery(othersQuery(slug));
  const othersN = others.data?.count ?? 0;

  // What each built-in draws, or null when it has nothing: Dream rides with Updates (not a widget of its own yet).
  const slot = (id: string): ReactNode => {
    if (id === 'updates')
      return lines.length > 0 || dream.data ? (
        <>
          {lines.length > 0 && update.data && (
            <Section name="Latest update" actions={<Ago at={update.data.updated_at ?? update.data.created_at} className="row-age" />}>
              <ul className="upd">
                {lines.map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
            </Section>
          )}
          <DreamSection slug={slug} actorId={actor.id} />
        </>
      ) : null;
    if (id === 'tasks')
      return (
        <>
          <Section name="Tasks" actions={<AllTasks owner={actor.id} />}>
            <OwnRows tasks={rest} needs={needs} label="Open tasks" />
            {doneN > 0 && (
              <Fold label="Done" text={`${doneN} this week`}>
                <OwnRows tasks={done.data?.tasks ?? []} needs={needs} label="Done tasks" list={`rows:${actor.id}:done`} />
              </Fold>
            )}
          </Section>
          {othersN > 0 && <OthersSection slug={slug} needs={needs} />}
        </>
      );
    if (id === 'files') return fileN > 0 ? <FilesSection slug={slug} list={actor.id} /> : null;
    if (id === 'tools') return toolN > 0 ? <ToolsSection slug={slug} name={actor.name} manage={manage} /> : null;
    const pin = pinOf.get(id);
    return pinShows(pin) ? <PinnedItem pin={pin} live={livePages.has(id)} /> : null;
  };
  const on = (id: string) => shown.some((w) => w.id === id);
  // Nothing yet only when nothing it shows this reader has anything, and never while its layout or pins are coming.
  const quiet =
    !layout.isPending &&
    !actor.working &&
    !waits.length &&
    !waiting.length &&
    !(on('updates') && (lines.length || dream.data)) &&
    !(on('tasks') && (rest.length || doneN || othersN || others.isPending)) &&
    !(on('files') && fileN) &&
    !(on('tools') && toolN) &&
    !shownPins.length &&
    !(pinned && pins.isPending);
  // Its pins could not be read (not refused) and it has nothing else: a fault to try again, never "Nothing yet".
  const pinsFailed = pinned && pins.isError && !pins.data && !refused(pins.error);
  return (
    <RecordPage
      {...head}
      state={quiet ? (pinsFailed ? 'fault' : 'empty') : 'ready'}
      empty={{ title: 'Nothing yet' }}
      reads={[pins]}
      figures={
        <FiguresStrip
          label={`${actor.name} at a glance`}
          figures={[
            { label: 'Open', value: tasks.length },
            { label: 'Done this week', value: doneN },
            { label: 'Turns today', value: turns },
            { label: 'Spend this month', value: fmtMoney(spend, { cents: true }) },
          ]}
        />
      }
      sections={
        <>
          {actor.working && (
            <Section name="Working" count={working.length || undefined}>
              {working.map((t) => (
                <OwnRow key={t.id} task={t} waits={waitsOn(t, needs)} />
              ))}
              {actor.status && (
                <p className="now-step">
                  {actor.status}
                  <span className="typing">
                    <i />
                    <i />
                    <i />
                  </span>
                </p>
              )}
            </Section>
          )}
          {waits.length > 0 && (
            <Section name="Waits on you" count={waits.length}>
              {waits.map((t) => {
                const { title, sub } = waitsRowCopy(t.title, flowById.get(t.id));
                return <OwnRow key={t.id} task={t} title={title} sub={sub} waits />;
              })}
            </Section>
          )}
          {waiting.length > 0 && (
            <Section name="Waiting" count={waiting.length}>
              {waiting.map((t) => (
                <OwnRow key={t.id} task={t} waits={false} sub={`On ${nameOf(t.turn?.who ?? '')}`} />
              ))}
            </Section>
          )}
          {shown.map((w) => {
            const drawn = slot(w.id);
            return drawn === null ? null : (
              <Sized key={w.id} height={w.height}>
                {drawn}
              </Sized>
            );
          })}
          <CopiesSection slug={slug} botId={bareId(actor.id)} actors={actors} />
        </>
      }
    />
  );
}

/* ---------------------------------------------------------------- settings */

const HOW: Record<RuleLine['how'], [IconName, string]> = {
  set: ['gear', 'From its settings'],
  own: ['rules', 'Its own'],
  outside: ['link', 'From outside'],
};
const KIND: Record<HistLine['kind'], [IconName, string]> = { run: ['play', 'Run'], set: ['gear', 'Setting'], learn: ['spark', 'Learned'] };
const HISTORY_ROWS = 40;

/** `pick`: opened at `?tab=model` (the Settings page's link), the model picker over Settings; closing it leaves Settings. */
function AgentSettings({ slug, actor, row, path, head, pick }: { slug: string; actor: Actor; row: AgentRow | undefined; path: string; head: Head; pick: boolean }) {
  const open = useAction('team.open');
  const actors = useActors();
  const groups = useQuery(groupsQuery);
  const pipelines = useQuery(pipelinesQuery);
  const computers = useQuery(computersQuery);
  const detail = useQuery(agentQuery(slug));
  const { data: models } = useQuery(modelsQuery);
  const instructions = useQuery(instructionsQuery(slug));
  const rules = useQuery(rulesQuery(slug));
  const runs = useQuery(runsQuery(slug));
  const learned = useQuery(learnedQuery(slug));
  const changes = useQuery(changesQuery(slug));
  const [editing, setEditing] = useState<'' | 'role' | 'model' | 'users' | 'credential' | 'instructions'>('');
  const newRule = useAction('agents.newRule');
  const openRule = useAction('rules.open');
  const close = (o: boolean) => !o && setEditing('');

  const botId = bareId(actor.id);
  const team = teamOf(groups.data ?? [], 'agent', botId);
  const manages = managedPipelines(pipelines.data ?? [], actor.id, slug);
  const owns = ownedStages(pipelines.data ?? [], actor.id, slug);
  const triggers = ((detail.data as { watchers?: AgentTriggerItem[] } | undefined)?.watchers ?? []) as AgentTriggerItem[];
  const reportsTo = row?.reports_to ?? detail.data?.reports_to ?? '';
  const bossName = detail.data?.reports_to_name;
  const boss = reportsTo ? actors.find((a) => bareId(a.id) === bareId(reportsTo)) : bossName ? actors.find((a) => a.name === bossName) : undefined;
  const computer = computers.data?.find((c) => c.id === row?.machine?.runner_id) ?? computers.data?.find((c) => c.bots?.includes(botId));
  const role = row?.description ?? detail.data?.description ?? '';
  const manage = row?.can_manage !== false;
  const users = row?.users ?? [];
  const history = historyOf(runs.data ?? [], learned.data ?? [], changes.data ?? []);
  const lead = (instructions.data?.content ?? '')
    .split(/\n\s*\n/)
    // a heading is the file's own title (often the agent's name): the lines start with what it says
    .filter((p) => !/^#+\s/.test(p.trim()))
    // read as prose: no list dashes, emphasis or code marks
    .map((p) => p.replace(/^\s*[-*]\s+/gm, '').replace(/\*\*|__|`/g, '').trim())
    .filter(Boolean)
    .slice(0, 2);

  return (
    <RecordPage
      {...head}
      sections={
        <>
          <Section name="Info">
            <Facts label="Info">
              <CopyFacts slug={slug} botId={botId} manage={manage} />
              {/* a role is a sentence: it wraps, and opens its editor (mates.css .fact.is-wrap) */}
              <div className="fact-wrap">
                <LabelValue label="Role" onEdit={manage ? () => setEditing('role') : undefined}>
                  {role || 'None'}
                </LabelValue>
              </div>
              <PickLine
                label="Team"
                options={(groups.data ?? []).map((g) => ({ value: g.id, label: g.name }))}
                value={team?.id ?? ''}
                shown="None"
                action={manage ? 'team.move' : undefined}
                input={(t) => ({ kind: 'agent', id: botId, team: t })}
              />
              <PickLine
                label="Reports to"
                options={actors.filter((a) => a.id !== actor.id).map((a) => ({ value: bareId(a.id), label: a.name }))}
                value={reportsTo}
                shown={detail.data?.reports_to_name ?? 'Nobody'}
                face={boss && <Avatar kind={boss.kind} name={boss.name} hue={boss.hue} size={22} decorative />}
                action={manage ? 'agents.setReportsTo' : undefined}
                input={(to) => ({ slug, to })}
              />
              {owns.length > 0 && (
                <LabelValue label="Owns">
                  <span className="fact-links">
                    {owns.map((o) => (
                      <Link key={`${o.pipelineId}:${o.stageId}`} className="verb" href={`/tasks/${encodeURIComponent(o.pipelineId)}?panel=${encodeURIComponent(`stage:${o.stageId}`)}`}>
                        {`${o.stageName} in ${o.pipelineName}`}
                      </Link>
                    ))}
                  </span>
                </LabelValue>
              )}
              {manages.length > 0 && (
                <LabelValue label="Manages">
                  <span className="fact-links">
                    {manages.map((p) => (
                      <Link key={p.id} className="verb" href={`/tasks/${encodeURIComponent(p.id)}?panel=pipeline`}>
                        {p.name}
                      </Link>
                    ))}
                  </span>
                </LabelValue>
              )}
              <LabelValue label="Works for" onEdit={manage ? () => setEditing('users') : undefined}>
                {users.length ? users.map((u) => u.name ?? u.id).join(', ') : 'Nobody'}
              </LabelValue>
              <LabelValue label="Model" onEdit={manage ? () => setEditing('model') : undefined}>
                {row ? modelLine(row, models?.models) : ''}
              </LabelValue>
              {!row?.agent && <PaidBy bot={botId} />}
              <LabelValue label="Limits">
                <Link href={`/limits?scope=${encodeURIComponent(`bot:${slug}`)}`}>Open in Limits</Link>
              </LabelValue>
              <PickLine
                label="Computer"
                options={(computers.data ?? []).map((c) => ({ value: c.id, label: c.label }))}
                value={row?.machine?.runner_id ?? computer?.id ?? ''}
                shown={row?.machine?.label ?? (row?.cloud_machine?.shared ? 'Shared' : 'None')}
                action={manage && computers.data?.length ? 'agents.move' : undefined}
                input={(c) => ({ slug, computer: c })}
                trail={
                  <Link className="ib ib-sm" href={`${path}?tab=computer`} aria-label="Open the computer" title="Open the computer">
                    <Icon name="arrow" />
                  </Link>
                }
              />
              <PagesLine agent={actor.id} />
            </Facts>
            {instructions.data && (
              <div className="ins">
                <div className="ins-head">
                  <span>Instructions</span>
                  <span className="grow" />
                  <IconButton
                    icon="edit"
                    size="sm"
                    quiet
                    label={manage ? 'Edit the instructions' : 'Request changes'}
                    onClick={() => setEditing('instructions')}
                  />
                </div>
                <Link className="ins-text" href={`${path}?tab=instructions`} title="Open the instructions">
                  {lead.map((p, i) => (
                    <p key={i}>{p}</p>
                  ))}
                </Link>
                {instructions.data.updated_at && <p className="ins-by">{stamp(instructions.data.updated_at)}</p>}
              </div>
            )}
            {row?.agent && manage && (
              <Foot>
                <button className="verb" type="button" onClick={() => setEditing('credential')}>
                  New credential
                </button>
              </Foot>
            )}
          </Section>
          <ReposSection slug={slug} name={actor.name} />
          <WakeRulesSection slug={slug} name={actor.name} manage={manage} />
          <TriggersSection name={actor.name} triggers={triggers} />
          <Section
            name="Rules"
            count={rules.data?.length}
            actions={<IconButton icon="plus" size="sm" quiet label="New rule" onClick={() => newRule.run({ slug })} />}
          >
            {(rules.data ?? []).map((r) => (
              <div key={r.key} className={r.off ? 'row rule is-off' : 'row rule'} title={r.text}>
                <span className="rule-how" title={HOW[r.how][1]}>
                  <Icon name={HOW[r.how][0]} />
                </span>
                <span className="row-title">
                  {r.text}
                  {(r.from || r.due) && <small className="rule-from">{[r.from && `From ${r.from}`, r.due && `Due ${r.due}`].filter(Boolean).join(', ')}</small>}
                </span>
                <span className="rule-marks">
                  {r.off && (
                    <span title="Paused">
                      <Icon name="pause" />
                    </span>
                  )}
                </span>
                {r.how === 'set' ? (
                  <span />
                ) : (
                  // Changing or removing it happens in the rule's own panel on the Rules page.
                  <Menu trigger={<IconButton icon="more" size="sm" quiet label="More" />}>
                    <MenuItem
                      label="Open"
                      icon="arrow"
                      onSelect={() => void openRule.run({ rule: r.key, kind: 'org', ...(r.how === 'outside' ? { scope: 'external' } : {}) })}
                    />
                  </Menu>
                )}
              </div>
            ))}
          </Section>
          <DecisionsSection slug={slug} />
          <Section name="History">
            {history.slice(0, HISTORY_ROWS).map((h) => (
              <HistRow key={h.key} h={h} />
            ))}
            {history.length > HISTORY_ROWS && <Fold label="Earlier" text={`${history.length - HISTORY_ROWS} more`} />}
          </Section>
          {editing === 'role' && (
            <EditDialog open onOpenChange={close} title="Role" label="Role" value={role} area action="agents.setRole" input={(r) => ({ slug, role: r })} />
          )}
          {editing === 'instructions' && (
            <InstructionsDialog open onOpenChange={close} slug={slug} manage={manage} content={instructions.data?.content ?? ''} />
          )}
          {editing === 'users' && <WorksForDialog open onOpenChange={close} slug={slug} name={actor.name} now={users.map((u) => u.id)} />}
          {row?.agent && <CredentialDialog open={editing === 'credential'} onOpenChange={close} slug={slug} name={actor.name} row={row} />}
          {row && (editing === 'model' || pick) && (
            <ModelPicker
              agent={row}
              open
              onOpenChange={(o) => {
                if (o) return;
                if (pick) void open.run({ who: slug, tab: 'settings' });
                else setEditing('');
              }}
            />
          )}
        </>
      }
    />
  );
}

const WAKE_EVENT_WORDS: Record<string, string> = {
  comment: 'On a message',
  message: 'On a message',
  status_or_relation: 'On a task change',
  task_created: 'When a task opens',
  '*': 'On any event',
};

const wakeEventLine = (event: string) => WAKE_EVENT_WORDS[event] ?? `On ${event.replaceAll('_', ' ')}`;

const wakeOutcomeLine = (outcome: string, name: string) => {
  if (outcome === 'wake') return `Wake ${name}`;
  if (outcome === 'note') return 'Keep as a note';
  if (outcome === 'ignore') return 'Archive';
  if (outcome === 'ask') return 'Leave for you';
  return outcome.replaceAll('_', ' ');
};

type WakeDraft = { id: string | null; revision?: number; event: string; outcome: string; ask: string };

/** Wake rules on the agent page: calm always-wakes floor + editable rule cards. */
function WakeRulesSection({ slug, name, manage }: { slug: string; name: string; manage: boolean }) {
  const q = useQuery(agentWakeRulesQuery(slug));
  const items = q.data ?? [];
  const [editing, setEditing] = useState<WakeDraft | null>(null);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    if (!editing) return;
    setBusy(true);
    try {
      await saveAgentWakeRule(slug, {
        ...(editing.id
          ? { id: editing.id, revision: editing.revision }
          : { event: editing.event, outcome: 'wake' }),
        ask: editing.ask,
      });
      setEditing(null);
      toast({ text: 'Saved the rule', kind: 'done' });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        void queryClient.invalidateQueries({ queryKey: agentWakeRulesQuery(slug).queryKey });
        toast({ text: 'Someone else changed this rule. Review the latest version.', kind: 'failed' });
        setEditing(null);
      } else {
        toast({ text: "Couldn't save the rule", kind: 'failed' });
      }
    } finally {
      setBusy(false);
    }
  };

  const remove = async (r: WakeRuleItem) => {
    setBusy(true);
    try {
      await removeAgentWakeRule(slug, r.id, r.revision);
      if (editing?.id === r.id) setEditing(null);
      toast({ text: 'Rule removed', kind: 'done' });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        void queryClient.invalidateQueries({ queryKey: agentWakeRulesQuery(slug).queryKey });
        toast({ text: 'Someone else changed this rule. Review the latest version.', kind: 'failed' });
      } else {
        toast({ text: "Couldn't remove the rule", kind: 'failed' });
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section
      name="Wake rules"
      count={items.length || undefined}
      actions={
        manage && (
          <Button variant="quiet" onClick={() => setEditing({ id: null, event: 'comment', outcome: 'wake', ask: '' })}>
            Add rule
          </Button>
        )
      }
    >
      <p className="wake-calm">Always wakes for people, @mentions, replies, and its own tasks.</p>
      <div className="wake-list">
        {items.map((r: WakeRuleItem) =>
          editing?.id === r.id ? (
            <div key={r.id} className="wake-edit">
              <div className="wake-meta">
                <span>{wakeEventLine(editing.event)}</span>
                <span>→</span>
                <span>{wakeOutcomeLine(editing.outcome, name)}</span>
              </div>
              <Field
                label="Only if"
                area
                value={editing.ask}
                onValueChange={(v) => setEditing({ ...editing, ask: v })}
                placeholder="Optional — leave blank to always run"
                autoFocus
              />
              <div className="wake-acts">
                <Button variant="quiet" disabled={busy} onClick={() => void remove(r)}>
                  Remove
                </Button>
                <span className="grow" />
                <Button variant="quiet" onClick={() => setEditing(null)}>
                  Cancel
                </Button>
                <Button variant="primary" busy={busy} onClick={() => void save()}>
                  Save
                </Button>
              </div>
            </div>
          ) : (
            <div key={r.id} className={r.enabled ? 'wake-card' : 'wake-card is-off'}>
              <div className="wake-main">
                <span className="wake-top">{`${wakeEventLine(r.event)} → ${wakeOutcomeLine(r.outcome, name)}`}</span>
                <span className={r.ask ? 'wake-if' : 'wake-if is-free'}>{r.ask || 'Always runs'}</span>
              </div>
              {manage && r.canEdit && (
                <span className="wake-tools">
                  <IconButton
                    icon="edit"
                    size="sm"
                    quiet
                    label="Edit rule"
                    onClick={() => setEditing({ id: r.id, revision: r.revision, event: r.event, outcome: r.outcome, ask: r.ask })}
                  />
                  <IconButton icon="close" size="sm" quiet label="Remove rule" onClick={() => void remove(r)} />
                </span>
              )}
            </div>
          ),
        )}
        {editing && editing.id === null && (
          <div className="wake-edit">
            <div className="wake-meta">
              <span>{wakeEventLine(editing.event)}</span>
              <span>→</span>
              <span>{wakeOutcomeLine(editing.outcome, name)}</span>
            </div>
            <Field
              label="Only if"
              area
              value={editing.ask}
              onValueChange={(v) => setEditing({ ...editing, ask: v })}
              placeholder="Optional — leave blank to always run"
              autoFocus
            />
            <div className="wake-acts">
              <span className="grow" />
              <Button variant="quiet" onClick={() => setEditing(null)}>
                Cancel
              </Button>
              <Button variant="primary" busy={busy} onClick={() => void save()}>
                Save
              </Button>
            </div>
          </div>
        )}
      </div>
    </Section>
  );
}

/** Triggers (repo watcher scripts) that open or update tasks for this agent. */
function TriggersSection({ name, triggers }: { name: string; triggers: readonly AgentTriggerItem[] }) {
  return (
    <Section name="Triggers" count={triggers.length || undefined}>
      <p className="wake-calm">{`Scripts that open or update tasks for ${name}`}</p>
      {triggers.length === 0 ? (
        <p className="wake-none">None</p>
      ) : (
        triggers.map((t) => (
          <div key={t.name} className="trigger-row">
            <Icon name="rules" />
            <span>
              <b>{t.name}</b>
              {t.where ? ` (${t.where})` : ''}
            </span>
            {t.last && <Ago at={t.last} className="row-age" />}
          </div>
        ))
      )}
    </Section>
  );
}

/** The pages this agent owns (backend/page_owners.py), its face in their Agent bar: given or taken back here, as in
    Settings › Page owners. A page it owns by default stays its own until another agent is given it. */
function PagesLine({ agent }: { agent: string }) {
  const owners = useQuery(pageOwnersQuery).data;
  const pages = Object.entries(owners?.pages ?? {});
  // who may change a page's owner is the company's owner or an admin, as the server's PUT checks: not this agent's managers
  const manage = owners?.canChange === true;
  const set = useAction('settings.setPageOwner');
  // what the server says owns each page now (its choice, its default, or the General Manager standing in); a change is a
  // choice, and the page reads again after it
  const owns = (row: PageOwnerRow) => row.bot === agent;
  const shown = pages.filter(([, r]) => owns(r)).map(([page, r]) => r.name ?? page).join(', ') || 'None';
  if (!manage) return <LabelValue label="Pages">{shown}</LabelValue>;
  return (
    <Menu
      trigger={
        <button type="button" className="fact is-edit">
          <span>Pages</span>
          <span className="fact-v">
            <span className="fact-t">{shown}</span>
            <span className="fact-pick">
              <Icon name="chevdown" />
            </span>
          </span>
        </button>
      }
    >
      {pages.map(([page, row]) => {
        const mine = owns(row);
        const byDefault = mine && (row.choice ?? 'default') === 'default';
        return (
          <MenuItem
            key={page}
            label={row.name ?? page}
            on={mine}
            disabled={byDefault}
            meta={byDefault ? 'Default' : undefined}
            onSelect={() => void set.run({ page, owner: mine ? 'default' : agent })}
          />
        );
      })}
    </Menu>
  );
}

function HistRow({ h }: { h: HistLine }) {
  const [icon, label] = h.bad ? (['alert', 'Stopped'] as const) : KIND[h.kind];
  const cells = (
    <>
      <span className="hist-kind" title={label}>
        <Icon name={icon} />
      </span>
      <span className="row-title">
        {h.title}
        {h.from && <small className="rule-from">From {h.from}</small>}
        {h.live && (
          <span className="typing">
            <i />
            <i />
            <i />
          </span>
        )}
      </span>
      <span className="row-pills">{h.bad ? <Pill flag>{h.bad}</Pill> : h.kind === 'learn' ? <Pill>Learned</Pill> : null}</span>
      <span className="hist-meta">
        <span className="num">{h.dur ?? ''}</span>
        <span className="num">{h.cost ? fmtMoney(h.cost, { cents: true }) : ''}</span>
        <Ago at={h.at} className="row-age" />
      </span>
    </>
  );
  const cls = ['row hist', h.bad && 'is-bad', h.kind === 'learn' && 'is-learn'].filter(Boolean).join(' ');
  return h.task ? (
    <Link className={cls} href={`/task/${encodeURIComponent(h.task)}`} title={h.title}>
      {cells}
    </Link>
  ) : (
    <div className={cls} title={h.title}>
      {cells}
    </div>
  );
}

/* ---------------------------------------------------------------- the instructions */

/** The whole instructions, read at a measure (mates.js insPage). Headings, lists and paragraphs; nothing else. */
function Instructions({ slug, path, head, manage }: { slug: string; path: string; head: Head; manage: boolean }) {
  const { data } = useSuspenseQuery(instructionsQuery(slug));
  const [editing, setEditing] = useState(false);
  const blocks = data.content.split(/\n\s*\n/).filter((b) => b.trim());
  return (
    <RecordPage
      {...head}
      state={blocks.length ? 'ready' : 'empty'}
      empty={{ title: 'No instructions yet' }}
      sections={
        <>
          <div className="ins-bar t-label">
            <Link className="ib ib-sm" href={`${path}?tab=settings`} aria-label="Back to Settings" title="Back to Settings">
              <Icon name="chevron" className="flip" />
            </Link>
            <b>Instructions</b>
            <span className="grow" />
            <IconButton icon="edit" size="sm" quiet label={manage ? 'Edit' : 'Request changes'} onClick={() => setEditing(true)} />
          </div>
          {editing && <InstructionsDialog open onOpenChange={setEditing} slug={slug} manage={manage} content={data.content} />}
          <article className="read">
            {blocks.map((b, i) => {
              const t = b.trim();
              if (/^#+\s/.test(t)) return <h2 key={i} className="t-head">{t.replace(/^#+\s*/, '')}</h2>;
              const items = t.split('\n');
              if (items.every((l) => /^\s*[-*]\s/.test(l)))
                return (
                  <ul key={i}>
                    {items.map((l, j) => (
                      <li key={j} className="t-read">{l.replace(/^\s*[-*]\s+/, '')}</li>
                    ))}
                  </ul>
                );
              return <p key={i} className="t-read">{t}</p>;
            })}
          </article>
        </>
      }
    />
  );
}

/**
 * Whoever manages the agent edits the whole text; anyone else says what should change. Either way it goes to Tico,
 * which makes the change on the agent's computer (the server has no route that writes it).
 */
function InstructionsDialog({
  open,
  onOpenChange,
  slug,
  manage,
  content,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  slug: string;
  manage: boolean;
  content: string;
}) {
  return manage ? (
    <EditDialog
      open={open}
      onOpenChange={onOpenChange}
      title="Instructions"
      label="Instructions"
      value={content}
      area
      action="agents.editInstructions"
      input={(text) => ({ slug, text })}
    />
  ) : (
    <EditDialog
      open={open}
      onOpenChange={onOpenChange}
      title="Request changes"
      label="What should change"
      value=""
      area
      verb="Send"
      action="agents.requestInstructions"
      input={(changes) => ({ slug, changes })}
    />
  );
}
