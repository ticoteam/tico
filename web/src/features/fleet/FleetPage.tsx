import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useRef, useState } from 'react';
import { useAction, run, refusal } from '@/actions';
import { directoryQuery, isPaused, meQuery, useMyId } from '@/data';
import { faultHides } from '@/data/readFault';
import { allPlansQuery, orgRows, isLive, isColour, latestByAuthor } from '@/features/alignment/exports';
import { goalsTreeQuery, goalQuery } from '@/features/company/exports';
import { latestUpdatesQuery, updateTitle } from '@/features/threads/exports';
import { firstPipeline, pipelinesQuery } from '@/features/tasks/routing';
import { NewTask } from '@/features/tasks/exports';
import { whoHref } from '@/features/team/routing';
import { FileLink } from '@/conversation/FileLink';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Link } from '@/kit/Link';
import { useCards } from '@/kit/Popover';
import { Select } from '@/kit/Select';
import { SkeletonRows } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { ReadFault } from '@/pagekinds';
import { Board } from './Board';
import { HomeChat } from './HomeChat';
import { labels, type Person, type Objective } from './model';
import type { FleetSearch } from './routing';

function NewGoal({
  people,
  goals,
  close,
  company,
  initialOwner,
}: {
  initialOwner?: string;
  people: Person[];
  goals: Objective[];
  close: () => void;
  company: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [title, setTitle] = useState('');
  const [owner, setOwner] = useState(initialOwner ?? (company ? 'company' : people[0]?.id));
  const [parent, setParent] = useState('');
  const field = useRef<HTMLInputElement>(null);
  const available = owner === 'company' ? company : people.some((p) => p.id === owner);
  const add = async () => {
    setBusy(true);
    const result = await run('goals.create', { title: title.trim(), owner, parent: goals.find((g) => g.id === parent)?.id }, { via: 'click' });
    if (!result.ok) toast(refusal(result, "Couldn't add goal"));
    // It may have been closed meanwhile, and another one opened.
    if (!field.current) return;
    if (result.ok) close();
    else setBusy(false);
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && close()}
      title="Add goal"
      actions={
        <>
          <Button onClick={close}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!title.trim() || !available} onClick={() => void add()}>
            Add goal
          </Button>
        </>
      }
    >
      <Field ref={field} label="Goal" value={title} onValueChange={setTitle} maxLength={300} placeholder="Reduce hosting costs by 15%" autoFocus />
      <Select
        label="Owner"
        value={owner ?? null}
        placeholder="Choose an owner"
        options={[...(company ? [{ value: 'company', label: 'Company' }] : []), ...people.map((p) => ({ value: p.id, label: p.name }))]}
        onValueChange={setOwner}
      />
      <Select
        label="Supports"
        value={parent}
        options={[{ value: '', label: 'No parent goal' }, ...goals.map((g) => ({ value: g.id, label: g.title }))]}
        onValueChange={setParent}
      />
    </Dialog>
  );
}

function Detail({
  g,
  close,
  people,
  chat,
  message,
  viewer,
}: {
  message?: (a: Person) => void;
  viewer?: string;
  g: Objective;
  close: () => void;
  people: Person[];
  chat: (a: Person) => string;
}) {
  const data = useQuery(goalQuery(g.id));
  const goal = faultHides(data) ? undefined : data.data?.goal;
  const owner = people.find((p) => p.id === g.owner);
  const note = goal?.status_note || goal?.checkins[0]?.body || goal?.body;
  const tasks = goal?.tasks.filter((t) => t.status === 'open') ?? [];
  /** A name that opens a chat with them. */
  function contact(a: Person) {
    if (!message)
      return (
        <Link className="mc-who" href={chat(a)} onClick={close}>
          {a.name}
        </Link>
      );
    if (a.id === viewer) return a.name;
    return (
      <button
        type="button"
        className="mc-who"
        aria-label={'Message ' + a.name}
        onClick={() => {
          close();
          message(a);
        }}
      >
        {a.name} <Icon name="sms" />
      </button>
    );
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && close()}
      title={g.title}
      actions={
        <>
          <Link className="btn btn-quiet" href={'/alignment?goal=' + encodeURIComponent(g.id)} onClick={close}>
            Open Alignment
          </Link>
          <Button variant="primary" onClick={close}>
            Done
          </Button>
        </>
      }
    >
      <Facts>
        <LabelValue label="Status">{labels[g.status]}</LabelValue>
        <LabelValue label="Owner">{owner ? contact(owner) : g.owner === 'company' ? 'Company' : g.ownerName || 'Not available'}</LabelValue>
      </Facts>
      {note && <p>{note}</p>}
      {data.isPending ? (
        <SkeletonRows rows={2} />
      ) : !goal ? (
        <p>
          <ReadFault what="Tasks" reads={[data]} inline />
        </p>
      ) : (
        tasks.length > 0 && (
          <div className="mc-tasks">
            <span className="f-label">Open tasks</span>
            {tasks.map((t) => {
              const assignee = people.find((p) => p.id === t.owner_id);
              return (
                <div key={String(t.id)} className="row">
                  <Link className="row-title" href={'/task/' + encodeURIComponent(String(t.id))} onClick={close}>
                    {String(t.title)}
                  </Link>
                  {assignee && <span className="row-sub">{contact(assignee)}</span>}
                </div>
              );
            })}
          </div>
        )
      )}
    </Dialog>
  );
}

export function FleetPage({ search = {} }: { search?: FleetSearch } = {}) {
  const navigate = useNavigate();
  const directory = useQuery(directoryQuery);
  const read = useQuery(goalsTreeQuery);
  const feed = useQuery(latestUpdatesQuery);
  const plans = useQuery(allPlansQuery);
  const me = useQuery(meQuery).data;
  const pipes = useQuery(pipelinesQuery);
  const pipeline = !faultHides(pipes) && firstPipeline(pipes.data ?? []);
  const [owner, assign] = useState<string>();
  const phone = useCards();
  const [adding, setAdding] = useState<{ owner?: string }>();
  const [conversation, setConversation] = useState<{ id: string; peers: string[] }>();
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
      paused: isPaused(a),
      hue: a.hue,
    };
  });
  const myId = useMyId();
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
  const message = (a: Person, peers: string[] = []) => setConversation({ id: a.id, peers: peers.includes(a.id) ? peers : [...peers, a.id] });
  const byId = new Map(people.map((a) => [a.id, a]));
  const selected = conversation && byId.get(conversation.id);
  const chat = (a: Person) => whoHref({ id: a.id, kind: a.human ? 'person' : 'agent', slug: a.slug });
  const updateSearch = (patch: Partial<FleetSearch>, opts?: { push?: boolean }) => {
    void navigate({
      to: '/fleet',
      search: (prev) => {
        const next: Record<string, unknown> = { ...prev, ...patch };
        for (const key of ['by', 'view', 'focus', 'scope', 'status', 'q'] as const) {
          if (next[key] === undefined) delete next[key];
        }
        return next as FleetSearch;
      },
      replace: !opts?.push,
    });
  };
  return (
    <>
      <Board
        people={people}
        viewer={myId}
        goals={goals}
        chat={chat}
        search={search}
        onSearchChange={updateSearch}
        mobile={phone ? { message, goal: (a) => setAdding({ owner: a.id }), allowed: new Set(allowed.map((a) => a.id)), waits: !me } : undefined}
        addBot={add.disabled ? undefined : () => void add.run()}
        addGoal={allowed.length || me?.role === 'owner' ? () => setAdding({}) : undefined}
        assign={pipeline ? (a) => assign(a.id) : undefined}
        detail={(g, close) => <Detail g={g} close={close} people={people} chat={chat} message={phone ? message : undefined} viewer={me?.id} />}
        plan={(p) => {
          const map = faultHides(plans) ? undefined : plans.data;
          const plan = map?.get(p.id) ?? (p.slug ? map?.get('bot:' + p.slug) : undefined);
          return (
            plan && (
              <FileLink file={plan.id} title={plan.title} aria-label={'Plan for ' + p.name} className={phone ? undefined : 'mc-square'}>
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
      {conversation && selected && (
        <HomeChat
          person={selected}
          peers={conversation.peers.flatMap((id) => byId.get(id) ?? [])}
          select={(id) => setConversation({ ...conversation, id })}
          close={() => setConversation(undefined)}
        />
      )}
      {adding && <NewGoal initialOwner={adding.owner} company={me?.role === 'owner'} people={allowed} goals={goals} close={() => setAdding(undefined)} />}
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
