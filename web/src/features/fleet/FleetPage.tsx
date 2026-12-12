import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useAction, run, refusal } from '@/actions';
import { directoryQuery, meQuery } from '@/data';
import { faultHides } from '@/data/readFault';
import { allPlansQuery, orgRows, isLive, isColour, latestByAuthor } from '@/features/alignment/exports';
import { goalsTreeQuery, goalQuery } from '@/features/company/exports';
import { latestUpdatesQuery, updateTitle } from '@/features/threads/exports';
import { firstPipeline, pipelinesQuery } from '@/features/tasks/routing';
import { NewTask } from '@/features/tasks/exports';
import { whoHref } from '@/features/team/routing';
import { FileLink } from '@/conversation/FileLink';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { Board } from './Board';
import { labels, type Person, type Objective } from './model';

function Sheet({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current;
    el?.showModal();
    return () => el?.close();
  }, []);
  return (
    <dialog className="mc-dialog" ref={ref} aria-label={title} onCancel={close}>
      <header>
        <h2>{title}</h2>
        <button className="mc-square" aria-label="Close" onClick={close}>
          <Icon name="close" />
        </button>
      </header>
      {children}
    </dialog>
  );
}

function NewGoal({ people, goals, close, company }: { people: Person[]; goals: Objective[]; close: () => void; company: boolean }) {
  const [busy, setBusy] = useState(false);
  return (
    <Sheet title="Add goal" close={close}>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          const draft = e.currentTarget;
          const form = new FormData(draft);
          const title = String(form.get('title')).trim();
          if (!title || busy) return;
          setBusy(true);
          const result = await run('goals.create', { title, owner: form.get('owner'), parent: form.get('parent') || undefined }, { via: 'click' });
          // The original sheet may have closed and another draft may already be open.
          if (!draft.isConnected) return;
          if (result.ok) close();
          else {
            setBusy(false);
            toast(refusal(result, "Couldn't add goal"));
          }
        }}
      >
        <label>
          Goal
          <input required name="title" maxLength={300} placeholder="Reduce hosting costs by 15%" />
        </label>
        <label>
          Owner
          <select required name="owner">
            {company && <option value="company">Company</option>}
            {people.map((p) => (
              <option value={p.id} key={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Supports
          <select name="parent">
            <option value="">No parent goal</option>
            {goals.map((g) => (
              <option key={g.id} value={g.id}>
                {g.title}
              </option>
            ))}
          </select>
        </label>
        <button className="mc-save" disabled={busy}>
          Add goal
        </button>
      </form>
    </Sheet>
  );
}

function Detail({ g, close, people, chat }: { g: Objective; close: () => void; people: Person[]; chat: (a: Person) => string }) {
  const data = useQuery(goalQuery(g.id));
  const goal = faultHides(data) ? undefined : data.data?.goal;
  const owner = people.find((p) => p.id === g.owner);
  return (
    <Sheet title={g.title} close={close}>
      <section>
        <b>{labels[g.status]}</b>
        {owner ? (
          <Link href={chat(owner)} onClick={close}>
            Owner · {owner.name}
          </Link>
        ) : g.owner === 'company' ? (
          'Company goal'
        ) : (
          g.ownerName || 'Owner unavailable'
        )}
        {data.isPending ? (
          'Loading…'
        ) : !goal ? (
          <button onClick={() => void data.refetch()}>Retry</button>
        ) : (
          <>
            <p>{goal.status_note || goal.checkins[0]?.body || goal.body}</p>
            <b>Open tasks</b>
            {!goal.tasks.some((t) => t.status === 'open') && <span>No linked tasks</span>}
            {goal.tasks
              .filter((t) => t.status === 'open')
              .map((t) => {
                const assignee = people.find((p) => p.id === t.owner_id);
                return (
                  <div key={String(t.id)}>
                    <Link href={'/task/' + encodeURIComponent(String(t.id))} onClick={close}>
                      {String(t.title)}
                    </Link>
                    {assignee && (
                      <Link href={chat(assignee)} onClick={close}>
                        {' '}
                        · {assignee.name}
                      </Link>
                    )}
                  </div>
                );
              })}
          </>
        )}
        <Link href={'/alignment?goal=' + encodeURIComponent(g.id)} onClick={close}>
          Open Alignment
        </Link>
      </section>
    </Sheet>
  );
}

export function FleetPage() {
  const directory = useQuery(directoryQuery);
  const read = useQuery(goalsTreeQuery);
  const feed = useQuery(latestUpdatesQuery);
  const plans = useQuery(allPlansQuery);
  const me = useQuery(meQuery).data;
  const pipes = useQuery(pipelinesQuery);
  const pipeline = !faultHides(pipes) && firstPipeline(pipes.data ?? []);
  const [owner, assign] = useState<string>();
  const [adding, setAdding] = useState(false);
  const add = useAction('team.addTeammate', { step: 'new' });
  const dir = faultHides(directory) ? undefined : directory.data;
  const rows = orgRows(dir?.actors ?? []);
  const latest = latestByAuthor(faultHides(feed) ? [] : (feed.data?.updates ?? []), dir);
  const people: Person[] = rows.map(({ actor: a, above }) => {
    const news = latest.get(a.id);
    return {
      id: a.id,
      name: a.name,
      human: a.kind === 'person',
      team: a.team,
      slug: a.slug,
      parent: above.at(-1),
      update: news ? updateTitle(news) : a.status,
      working: a.working,
    };
  });
  const allowed = people.filter((p, i) => me?.role === 'owner' || p.id === me?.id || rows[i]?.above.includes(me?.id ?? ''));
  const goals: Objective[] = (faultHides(read) ? [] : (read.data?.goals ?? [])).filter(isLive).map((g) => ({
    id: g.id,
    title: g.title,
    owner: dir?.byId[g.owner_id]?.id ?? g.owner_id,
    ownerName: g.owner_name,
    note: g.status_note || g.checkin?.body || undefined,
    parent: g.parent_id ?? undefined,
    status: isColour(g.status)
      ? g.status
      : g.checkin?.signal === 'at_risk'
        ? 'yellow'
        : g.checkin?.signal === 'off_track'
          ? 'red'
          : g.checkin?.signal === 'on_track'
            ? 'green'
            : 'gray',
  }));
  const chat = (a: Person) => whoHref({ id: a.id, kind: a.human ? 'person' : 'agent', slug: a.slug });
  return (
    <>
      <Board
        people={people}
        viewer={me?.id}
        goals={goals}
        chat={chat}
        addBot={add.disabled ? undefined : () => void add.run()}
        addGoal={allowed.length || me?.role === 'owner' ? () => setAdding(true) : undefined}
        assign={pipeline ? (a) => assign(a.id) : undefined}
        detail={(g, close) => <Detail g={g} close={close} people={people} chat={chat} />}
        plan={(p) => {
          const map = faultHides(plans) ? undefined : plans.data;
          const plan = map?.get(p.id) ?? (p.slug ? map?.get('bot:' + p.slug) : undefined);
          return (
            plan && (
              <FileLink file={plan.id} title={plan.title} aria-label={'Plan for ' + p.name} className="mc-square">
                <Icon name="file" />
              </FileLink>
            )
          );
        }}
        notice={
          <>
            {directory.isPending || read.isPending ? 'Loading…' : null}
            {faultHides(directory) && <button onClick={() => void directory.refetch()}>Retry directory</button>}
            {faultHides(read) && <button onClick={() => void read.refetch()}>Retry goals</button>}
            {faultHides(plans) && <button onClick={() => void plans.refetch()}>Retry plans</button>}
            {faultHides(pipes) && <button onClick={() => void pipes.refetch()}>Retry loading task pipelines</button>}
            {faultHides(feed) && <button onClick={() => void feed.refetch()}>Retry updates</button>}
          </>
        }
      />
      {adding && <NewGoal company={me?.role === 'owner'} people={allowed} goals={goals} close={() => setAdding(false)} />}
      {owner && pipeline && pipes.data && (
        <NewTask
          open
          pipelines={pipes.data}
          pipeline={pipeline}
          owner={owner}
          shows={() => false}
          onOpenChange={(open) => {
            if (!open) assign(undefined);
          }}
        />
      )}
    </>
  );
}
