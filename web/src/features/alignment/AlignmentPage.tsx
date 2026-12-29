import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useEffect, useMemo, useState, type CSSProperties } from 'react';
import { directoryQuery, isPaused, meQuery, type Actor } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { useDrag, announce } from '@/kit/Drag';
import { SettledSearch } from '@/kit/Field';
import { SkeletonRows } from '@/kit/Skeleton';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { Segmented } from '@/kit/Segmented';
import { List } from '@/pagekinds';
import { goalsTreeQuery, type TreeGoal } from '@/features/company/exports';
import { whoHref } from '@/features/team/routing';
import { latestUpdatesQuery, updateRest, updateTitle, type Cadence, type MissedUpdate, type Update } from '@/features/threads/exports';
import { GoalList } from './Goals';
import { bareId, cadenceLabel, COMPANY, companyGoals, goalsByOwner, isOverdue, latestByAuthor, moveTargets, myTeam, orgRows, placeGoal, shownRows, type MoveTarget, type OrgRow, type Shown, updateAt } from './model';
import { takesGoal, usePress } from './parts';
import { allPlansQuery, COMPANY_PLAN_TARGET, PlanChip, type PlanRef } from './plans';
import type { AlignmentSearch } from './routing';
import { UpdateDrawer } from './UpdateDrawer';
import './alignment.css';

/* Alignment: the company's goals over the org chart, every teammate with their own goals on the left and their newest
   update on the right. Filters: My team or All, Yellow & red, Search. An update opens in a pop-up over the chart
   (`?open=`), so the chart never moves under it. */

const SCOPES = [
  { value: 'team', label: 'My team' },
  { value: 'all', label: 'All' },
] as const;

export function AlignmentPage({ search }: { search: AlignmentSearch }) {
  const press = usePress();
  const tree = useSuspenseQuery(goalsTreeQuery).data;
  const updatesQuery = useQuery(latestUpdatesQuery);
  const plansQuery = useQuery(allPlansQuery);
  const dirQuery = useQuery(directoryQuery);
  const feed = updatesQuery.data;
  const plans = plansQuery.data;
  const dir = dirQuery.data;
  const signedIn = useQuery(meQuery).data;
  const me = signedIn?.id;
  const owner = signedIn?.role === 'owner';
  const [folded, setFolded] = useState<ReadonlySet<string>>(new Set());

  const rows = useMemo(() => orgRows(dir?.actors ?? []), [dir]);
  const goals = useMemo(() => goalsByOwner(tree.goals, dir), [tree.goals, dir]);
  const latest = useMemo(() => latestByAuthor(feed?.updates ?? [], dir), [feed, dir]);
  const missedFor = (actor: Actor | undefined, update: Update | undefined) => {
    if (!actor || actor.kind !== 'agent') return undefined;
    const miss = feed?.missed?.[bareId(actor.id)] ?? (actor.slug ? feed?.missed?.[actor.slug] : undefined);
    return miss && (!update?.day || miss.day > update.day) ? miss : undefined;
  };
  const team = useMemo(() => myTeam(rows, me), [rows, me]);
  const top = useMemo(() => companyGoals(tree.goals), [tree.goals]);
  // The lists the viewer may put in order: the company's for its owner; a teammate's for them and anyone above them.
  const mayArrange = useMemo(() => (r: OrgRow | null) => owner || (!!r && (r.actor.id === me || (!!me && r.above.includes(me)))), [owner, me]);
  const targets = useMemo(() => moveTargets(rows, goals, top, mayArrange), [rows, goals, top, mayArrange]);
  // A goal the address names is shown even when its owner is outside My team.
  const named = search.goal ? tree.goals.find((g) => g.id === search.goal) : undefined;
  const namedOwner = named && (dir?.byId[named.owner_id]?.id ?? named.owner_id);
  const scope = search.scope ?? (namedOwner && namedOwner !== COMPANY && !team.has(namedOwner) ? 'all' : 'team');
  const shown = shownRows(rows, { scope, risk: search.status === 'at_risk', words: search.q ?? '', folded }, team, goals, latest);

  useEffect(() => {
    if (search.goal) document.querySelector(`[data-goal="${CSS.escape(search.goal)}"]`)?.scrollIntoView({ block: 'center' });
  }, [search.goal, dir]);

  // A goal dropped on another goal goes before it; dropped on a list, it goes last. The list's owner becomes its owner.
  // Only a list the viewer may put in order takes a drop, and another owner's only a goal the viewer may hand on.
  const drag = useDrag({
    zones: '.al .al-goal, .al .al-goals',
    // the title drags (a press without a move still edits it); the dot, ⋯ and a box being typed in stay clicks
    controls: 'input, a, .al-dot, .al-more, .al-add-btn, .al-add-quiet, .al-fold, .al-latest',
    takes: takesGoal,
    drop: (zone, dragged) => {
      const gid = (dragged as HTMLElement).dataset.goal;
      const list = zone.closest<HTMLElement>('.al-goals');
      const owner = list?.dataset.owner;
      if (!gid || !owner) return;
      const before = zone.classList.contains('al-goal') ? ((zone as HTMLElement).dataset.goal ?? null) : null;
      const now = [...list.querySelectorAll<HTMLElement>('.al-goal')].map((el) => el.dataset.goal ?? '');
      const order = placeGoal(now, gid, before);
      void press('goals.move', { goal: gid, owner, order });
      announce('Goal moved');
    },
  });

  const filter = (input: { scope?: 'team' | 'all'; risk?: boolean; q?: string }) => void press('alignment.filter', input);
  const fold = (id: string) => setFolded((f) => (f.has(id) ? new Set([...f].filter((x) => x !== id)) : new Set([...f, id])));
  const filtering = search.status === 'at_risk' || !!search.q;
  const planFor = (actor: Actor): PlanRef | undefined =>
    plans?.get(actor.id) ?? (actor.slug ? plans?.get(`bot:${actor.slug}`) : undefined);
  const companyPlan = plans?.get(COMPANY_PLAN_TARGET);
  const plansLoading = plansQuery.isPending && !plans;
  const plansError = plansQuery.isError && !plans;
  const retryPlans = () => void plansQuery.refetch();
  const updatesLoading = updatesQuery.isPending && !feed;
  // not read: no "—", which says the agent never wrote one
  const updatesError = updatesQuery.isError && !feed;

  return (
    <List
      className="al"
      title="Goals & Plans"
      path="/alignment"
      search={<SettledSearch label="Search" placeholder="Search" value={search.q ?? ''} onSettle={(q) => filter({ q })} />}
      sections={
        <>
          <div className="al-bar">
            <Segmented label="Whose goals" options={SCOPES} value={scope} onValueChange={(v) => filter({ scope: v })} />
            <button type="button" className="pill al-risk" aria-pressed={search.status === 'at_risk'} onClick={() => filter({ risk: search.status !== 'at_risk' })}>
              <span className="al-dot is-still" data-c="yellow" aria-hidden />
              <span className="al-dot is-still" data-c="red" aria-hidden />
              Yellow &amp; red
            </button>
          </div>
          <section className="al-co" aria-label="Company goals">
            <div className="al-co-top">
              <GoalList owner={COMPANY} goals={top} drag={drag} mayAdd={mayArrange(null)} selected={search.goal} addLabel="Add company goal" targets={targets} />
              <div className="al-co-plan">
                <PlanChip
                  target={COMPANY_PLAN_TARGET}
                  plan={companyPlan}
                  loading={plansLoading}
                  error={plansError}
                  onRetry={retryPlans}
                  maySet={owner || top.some((g) => g.may_edit)}
                  label="Company plan"
                  ownerName="the company"
                />
              </div>
            </div>
          </section>
          <section className="al-org" aria-label="Teammates">
            {shown.length > 0 && (
              <div className="al-row al-head" aria-hidden>
                <span>Teammate</span>
                <span>Goals</span>
                <span>Plan</span>
                <span>Updates</span>
              </div>
            )}
            {shown.map((s) => (
              <Teammate
                key={s.row.actor.id}
                s={s}
                goals={goals.get(s.row.actor.id) ?? []}
                plan={planFor(s.row.actor)}
                plansLoading={plansLoading}
                plansError={plansError}
                onRetryPlans={retryPlans}
                update={latest.get(s.row.actor.id)}
                missed={missedFor(s.row.actor, latest.get(s.row.actor.id))}
                updatesLoading={updatesLoading}
                updatesError={updatesError}
                cadence={cadenceOf(feed?.cadence, s.row.actor)}
                folded={!filtering && folded.has(s.row.actor.id)}
                onFold={s.row.reports && !filtering ? () => fold(s.row.actor.id) : undefined}
                drag={drag}
                mayAdd={mayArrange(s.row)}
                targets={targets}
                selected={search.goal}
                open={search.open}
              />
            ))}
            {!shown.length &&
              (dirQuery.isPending && !dir ? (
                <SkeletonRows label="Loading teammates" />
              ) : dirQuery.isError && !dir ? (
                <p className="al-none al-fault">
                  <span>Couldn&apos;t load teammates</span>
                  <button type="button" className="al-retry" onClick={() => void dirQuery.refetch()}>
                    Retry
                  </button>
                </p>
              ) : (
                <p className="al-none">{filtering ? 'No one matches' : 'No teammates yet'}</p>
              ))}
          </section>
          {search.open && (
            <UpdateDrawer
              key={search.open}
              id={search.open}
              goals={(author) => goals.get(dir?.byId[author]?.id ?? author) ?? []}
              missed={(author) => {
                const actor = dir?.byId[author];
                return missedFor(actor, actor ? latest.get(actor.id) : undefined);
              }}
              cadence={(author) => {
                const a = dir?.byId[author];
                const c = cadenceOf(feed?.cadence, a);
                return c && a ? { bot: a.slug ?? bareId(a.id), c } : undefined;
              }}
            />
          )}
        </>
      }
    />
  );
}

/** An agent's cadence, under its slug or its bare id; a person writes no update. */
function cadenceOf(all: Record<string, Cadence> | undefined, a: Actor | undefined): Cadence | undefined {
  if (!all || !a || a.kind !== 'agent') return undefined;
  return (a.slug && all[a.slug]) || all[bareId(a.id)];
}

interface TeammateProps {
  s: Shown;
  goals: readonly TreeGoal[];
  plan: PlanRef | undefined;
  plansLoading: boolean;
  plansError: boolean;
  onRetryPlans: () => void;
  update: Update | undefined;
  missed: MissedUpdate | undefined;
  updatesLoading: boolean;
  updatesError: boolean;
  cadence: Cadence | undefined;
  folded: boolean;
  onFold?: () => void;
  drag: (el: HTMLElement | null) => void;
  /** The viewer is this teammate, above them, or the company's owner: the goal writes take theirs. */
  mayAdd: boolean;
  /** Where a goal of theirs the viewer may hand on can go (Move to). */
  targets: readonly MoveTarget[];
  selected?: string;
  open?: string;
}

function Teammate({ s, goals, plan, plansLoading, plansError, onRetryPlans, update, missed, updatesLoading, updatesError, cadence, folded, onFold, drag, mayAdd, targets, selected, open }: TeammateProps) {
  const { actor, depth, reports }: OrgRow = s.row;
  return (
    <div className={s.context ? 'al-row is-context' : 'al-row'} style={{ '--d': depth } as CSSProperties} data-target={`teammate:${actor.id}`}>
      <div className="al-who">
        {onFold ? (
          <IconButton icon="chevdown" size="sm" quiet className={folded ? 'al-fold is-folded' : 'al-fold'} label={folded ? `Show ${reports} under ${actor.name}` : `Hide ${reports} under ${actor.name}`} aria-expanded={!folded} onClick={onFold} />
        ) : (
          <span className="al-fold" aria-hidden />
        )}
        <Link className="al-who-link" href={whoHref(actor)} title={actor.name}>
          <Avatar kind={actor.kind} name={actor.name} hue={actor.hue} live={actor.working} size={22} decorative />
          <span className="al-name">{actor.name}</span>
          {isPaused(actor) && <Pill flag>Paused</Pill>}
        </Link>
      </div>
      {!s.context && <GoalList owner={actor.id} goals={goals} drag={drag} mayAdd={mayAdd} selected={selected} targets={targets} quietAdd={actor.name} />}
      {!s.context && (
        <div className="al-plan-col">
          <PlanChip target={actor.id} plan={plan} loading={plansLoading} error={plansError} onRetry={onRetryPlans} maySet={mayAdd} ownerName={actor.name} compact />
        </div>
      )}
      {!s.context && actor.kind !== 'agent' && (
        <div className="al-up is-empty">
          <span className="al-none" title="People write no update cycle">
            —
          </span>
        </div>
      )}
      {!s.context && actor.kind === 'agent' && (
        <div className="al-up">
          {!updatesError && <UpdatesCell actor={actor} update={update} missed={missed} loading={updatesLoading} cadence={cadence} open={open} />}
        </div>
      )}
    </div>
  );
}

/** An agent's updates as one control: its cadence and when it last wrote ("7-day · Dec 4"), "Overdue" once the cadence
    has passed, "—" before its first. A peek over it shows the headline; a press opens the update's pop-up, or, with
    none yet, the pop-up where its schedule is set and one is asked for. */
function UpdatesCell({ actor, update, missed, loading, cadence, open }: { actor: Actor; update: Update | undefined; missed: MissedUpdate | undefined; loading: boolean; cadence: Cadence | undefined; open?: string }) {
  const press = usePress();
  if (loading && !update && !cadence) {
    return <span className="al-up-skel" role="status" aria-label={`Loading updates for ${actor.name}`} />;
  }
  const target = update ? update.id : actor.id;
  const late = isOverdue(update, cadence?.every_hours);
  const rest = update ? updateRest(update) : '';
  return (
    <button
      type="button"
      className={['al-latest', target === open && 'is-selected', missed && 'is-missed'].filter(Boolean).join(' ')}
      data-target={update ? `update:${update.id}` : `updates:${actor.id}`}
      aria-label={missed ? `Missed update from ${actor.name}: ${missed.reason}` : update ? `Latest update from ${actor.name}: ${updateTitle(update)}${late ? ', overdue' : ''}` : `Updates from ${actor.name}: none yet`}
      onClick={() => void press('updates.open', { update: target })}
    >
      {cadence && <span className="al-cad">{cadenceLabel(cadence.every_hours)}</span>}
      {cadence && (
        <span className="al-sep" aria-hidden>
          ·
        </span>
      )}
      {missed ? <span className="al-late">Missed</span> : late ? <span className="al-late">Overdue</span> : update ? <Ago at={updateAt(update)} className="row-age" /> : <span className="al-none">—</span>}
      {missed && <span className="al-miss-why">{missed.reason}</span>}
      <span className="al-peek" aria-hidden>
        {missed ? (
          <>
            <b className="al-peek-t">Missed update</b>
            <span className="al-peek-b">{missed.reason}</span>
          </>
        ) : update ? (
          <>
            <span className="al-peek-k">
              Latest update · <Ago at={updateAt(update)} />
              {late && ' · Overdue'}
            </span>
            <b className="al-peek-t">{updateTitle(update)}</b>
            {rest && <span className="al-peek-b">{rest}</span>}
          </>
        ) : (
          <>
            <b className="al-peek-t">No updates yet</b>
            <span className="al-peek-b">Click to change frequency or request an update.</span>
          </>
        )}
      </span>
    </button>
  );
}
