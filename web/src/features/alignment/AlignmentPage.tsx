import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useEffect, useMemo, useState, type CSSProperties } from 'react';
import { directoryQuery, meQuery, type Actor } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { useDrag, announce } from '@/kit/Drag';
import { SettledSearch } from '@/kit/Field';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Segmented } from '@/kit/Segmented';
import { List } from '@/pagekinds';
import { goalsTreeQuery, type TreeGoal } from '@/features/company/exports';
import { latestUpdatesQuery, updateHistoryQuery, updateTitle, type Cadence, type Update } from '@/features/threads/exports';
import { GoalList } from './Goals';
import { bareId, CADENCES, cadenceLabel, cadenceWords, COMPANY, companyGoals, goalsByOwner, latestByAuthor, moveTargets, myTeam, orgRows, placeGoal, shownRows, type MoveTarget, type OrgRow, type Shown } from './model';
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
  const feed = useQuery(latestUpdatesQuery).data;
  const plans = useQuery(allPlansQuery).data;
  const dir = useQuery(directoryQuery).data;
  const signedIn = useQuery(meQuery).data;
  const me = signedIn?.id;
  const owner = signedIn?.role === 'owner';
  const [folded, setFolded] = useState<ReadonlySet<string>>(new Set());

  const rows = useMemo(() => orgRows(dir?.actors ?? []), [dir]);
  const goals = useMemo(() => goalsByOwner(tree.goals, dir), [tree.goals, dir]);
  const latest = useMemo(() => latestByAuthor(feed?.updates ?? [], dir), [feed, dir]);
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
    controls: 'input, a, .al-dot, .al-more, .al-add-btn, .al-fold, .al-latest, .al-cad, .al-hist',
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

  return (
    <List
      className="al"
      title="Alignment"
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
                <PlanChip target={COMPANY_PLAN_TARGET} plan={companyPlan} maySet={owner || top.some((g) => g.may_edit)} label="Company plan" ownerName="the company" />
              </div>
            </div>
          </section>
          <section className="al-org" aria-label="Teammates">
            {shown.length > 0 && (
              <div className="al-row al-head" aria-hidden>
                <span>Teammate</span>
                <span>Goals</span>
                <span>Plan</span>
                <span>Latest update</span>
              </div>
            )}
            {shown.map((s) => (
              <Teammate
                key={s.row.actor.id}
                s={s}
                goals={goals.get(s.row.actor.id) ?? []}
                plan={planFor(s.row.actor)}
                update={latest.get(s.row.actor.id)}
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
            {!shown.length && <p className="al-none">{filtering ? 'No one matches' : 'No teammates yet'}</p>}
          </section>
          {search.open && (
            <UpdateDrawer
              key={search.open}
              id={search.open}
              goals={(author) => goals.get(dir?.byId[author]?.id ?? author) ?? []}
              cadence={(author) => cadenceOf(feed?.cadence, dir?.byId[author])?.every_hours}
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
  update: Update | undefined;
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

function Teammate({ s, goals, plan, update, cadence, folded, onFold, drag, mayAdd, targets, selected, open }: TeammateProps) {
  const press = usePress();
  const { actor, depth, reports }: OrgRow = s.row;
  return (
    <div className={s.context ? 'al-row is-context' : 'al-row'} style={{ '--d': depth } as CSSProperties} data-target={`teammate:${actor.id}`}>
      <div className="al-who">
        {onFold ? (
          <IconButton icon="chevdown" size="sm" quiet className={folded ? 'al-fold is-folded' : 'al-fold'} label={folded ? `Show ${reports} under ${actor.name}` : `Hide ${reports} under ${actor.name}`} aria-expanded={!folded} onClick={onFold} />
        ) : (
          <span className="al-fold" aria-hidden />
        )}
        <Avatar kind={actor.kind} name={actor.name} hue={actor.hue} live={actor.working} size={22} />
        <span className="al-name">{actor.name}</span>
      </div>
      {!s.context && <GoalList owner={actor.id} goals={goals} drag={drag} mayAdd={mayAdd} selected={selected} targets={targets} />}
      {!s.context && (
        <div className="al-plan-col">
          <PlanChip target={actor.id} plan={plan} maySet={mayAdd} ownerName={actor.name} />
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
          {cadence && <CadenceTag bot={actor.slug ?? bareId(actor.id)} c={cadence} />}
          {update ? (
            <button
              type="button"
              className={update.id === open ? 'al-latest is-selected' : 'al-latest'}
              data-target={`update:${update.id}`}
              title={updateTitle(update)}
              onClick={() => void press('updates.open', { update: update.id })}
            >
              <span className="al-headline">{updateTitle(update)}</span>
              <Ago at={update.updated_at ?? update.created_at} className="row-age" />
            </button>
          ) : (
            <History author={bareId(actor.id)} name={actor.name} />
          )}
        </div>
      )}
    </div>
  );
}

/** A teammate with no update out of the archive: "No update yet", which opens their past updates (an archived one
    stays reachable from here) and says so when there are none. Read only once opened. */
function History({ author, name }: { author: string; name: string }) {
  const press = usePress();
  const [open, setOpen] = useState(false);
  const q = useQuery({ ...updateHistoryQuery(author), enabled: open });
  const past = q.data ?? [];
  return (
    <Menu
      open={open}
      onOpenChange={setOpen}
      trigger={
        <button type="button" className="al-none al-hist" aria-label={`Past updates from ${name}`}>
          No update yet
        </button>
      }
    >
      {past.map((u) => (
        <MenuItem key={u.id} label={updateTitle(u)} onSelect={() => void press('updates.open', { update: u.id })} />
      ))}
      {!past.length && <MenuItem label={q.isSuccess ? 'None yet' : q.isError ? "Couldn't load" : 'Loading'} disabled onSelect={() => {}} />}
    </Menu>
  );
}

/** How often an agent writes its update, in hours: a tag that opens the choices when the viewer may change it. Its
    update stays fresh that long; then it is asked for a new one. */
function CadenceTag({ bot, c }: { bot: string; c: Cadence }) {
  const press = usePress();
  const label = cadenceLabel(c.every_hours);
  const cycle = `Update cycle: ${cadenceWords(c.every_hours)}`;
  if (!c.may_edit)
    return (
      <span className="pill al-cad" title={cycle}>
        {label}
      </span>
    );
  return (
    <Menu
      trigger={
        <button type="button" className="pill al-cad" aria-label={`Writes ${cadenceWords(c.every_hours)}: change`} title={`${cycle} — click to change`}>
          {label}
        </button>
      }
    >
      {CADENCES.map((h) => (
        <MenuItem key={h} label={cadenceLabel(h)} on={h === c.every_hours} onSelect={() => void press('updates.setCadence', { bot, every_hours: h })} />
      ))}
    </Menu>
  );
}
