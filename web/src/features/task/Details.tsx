import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useRef, useState, type ReactNode } from 'react';
import { run } from '@/actions';
import type { TaskRequirement } from '@/api/schema';
import { Ago } from '@/kit/Ago';
import { DatePick } from '@/kit/DatePick';
import { DateText } from '@/kit/DateText';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { ContextMenu, Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover/sheet';
import { Row } from '@/kit/Row';
import { toast } from '@/kit/Toast';
import { PageBody, Section } from '@/pagekinds';
import { meQuery, useActorIdentity } from '@/data';
import { OPEN_THREAD_KEY, writePref } from '@/prefs';
import { LinkSync, SyncBanners } from '@/features/sync/exports';
import { whoHref } from '@/features/team/routing';
import { ActorItems, OwnerMenu, tagsOf } from './Head';
import { EditKv, Inline, Kv, saved } from './Fact';
import { Meetings, MoreFacts, PublicFacts, repeatsOwner, SizeFact, useNames, WaitFact, WaitOn } from './Facts';
import { previewed, reviewSlug } from './Comments';
import { answerable, DETAILS, emailOf, failedToast, FROM_DETAILS, mediaOf, tabAddress } from './model';
import { TaskMedia } from './Media';
import { NewPage } from './NewPage';
import { Face, Mark, NameOf, Go, isActor } from './parts';
import { taskFilesQuery, type TaskData } from './queries';
import { useTaskWords } from './routing';
import { Sessions } from './sessions';
import { StageButton } from './StageSheet';
import { titleTags } from './shell';
import type { Tab } from './tabs';

/* Details (more.js detailsBody, v3): what it is judged by, then its properties in one aligned grid with no head of its
   own (one fact a row: Owner, Requester, Stage, Due, Sessions, Opened), then Done when (what it needs to leave its
   stage, a checklist with its progress), then the work, then the record. A section with nothing in it is not drawn;
   what is finished folds into one row on the same grid ("2 met ›"); the record is one quiet line at the foot (its
   number, Facts ›) that opens into the same grid. Each fact edits in place and saves at once; Add (and a section's
   quiet +) opens a new line in its section. A page, a file or an email reads as one by its icon wherever it is named. */

/** What a new line is being written for: the Add menu's choices. */
export type Adding = 'subtask' | 'depends_on' | 'blocks' | 'related' | 'ask' | 'link' | 'page';

const taskHref = (n: number | null | undefined, id: string) => `/task/${n ?? id}`;
const day = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const domainOf = (url: string) => {
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return '';
  }
};

interface Linked {
  id: string;
  title: string;
  number?: number | null;
  owner?: string | null;
  stage?: string | null;
  done?: boolean;
}

function TaskLine({ t }: { t: Linked }) {
  return (
    <Row className={t.done ? 'task has-stage is-done' : 'task has-stage'} title={t.title} href={taskHref(t.number, t.id)} target={`task:${t.number ?? t.id}`}>
      <span className="row-mark">{t.done ? <Icon name="check" /> : null}</span>
      <span className="row-title">{t.title}</span>
      <span className="row-sub">
        <span className="row-pills" />
        <span className="row-stage">{t.stage ?? ''}</span>
      </span>
      {t.owner ? <Face id={t.owner} decorative /> : <span className="av-gap" />}
      <span className="row-age" />
    </Row>
  );
}

/** A new line at the end of its section (more.js "is-new"). */
function NewLine({ children }: { children: ReactNode }) {
  return (
    <div className="dt-line is-new">
      <span className="dt-mark" />
      {children}
    </div>
  );
}

/** Ask someone: what they are asked to OK, and who. */
function AskLine({ t, onEnd }: { t: TaskData; onEnd: () => void }) {
  const [to, setTo] = useState<string | null>(null);
  return (
    <div className="dt-line is-new is-ask">
      <span className="dt-mark" />
      <Inline
        label="What to OK"
        placeholder="What to OK"
        onSave={(line) => (to ? saved('task.ask', { task: t.id, to, line }) : Promise.resolve('Pick who'))}
        onEnd={onEnd}
      />
      <Menu
        trigger={
          <button className="tv-pick" type="button" aria-label={to ? 'Who is asked' : 'Pick who'}>
            {to ? <Face id={to} decorative /> : <Icon name="people" />}
          </button>
        }
      >
        <ActorItems current={to} onPick={setTo} />
      </Menu>
    </div>
  );
}

/** The icon that says a row is a page, a file or an email rather than a task. */
const kindOf = (x: Pick<Tab, 'email' | 'doc'> | undefined): 'mail' | 'rules' | 'file' => (x?.email ? 'mail' : x?.doc ? 'rules' : 'file');

/** A requirement's mark: ✓ once met, the amber dot while it waits on the reader, else the hollow ring. */
function ReqMark({ r }: { r: TaskRequirement }) {
  if (r.met || !answerable(r)) return <Mark met={r.met} />;
  return (
    <span className="dt-mark">
      <FlowMark size={8} />
    </span>
  );
}

/** How a row of Details opens a thing in the preview sheet: the agent's session the address names stays beside it, as
    Comments keeps it; on a phone, where the sheet covers Details' own card, closing it comes back to Details. */
function useOpening(): { session?: string; state?: Record<string, unknown> } {
  const { session } = useTaskWords();
  const cards = useCards();
  return { ...(session && { session }), ...(cards && { state: { [FROM_DETAILS]: true } }) };
}

/** A requirement as a row. One about a page, a file or an email names it by its icon, and the whole row opens it in the
    preview sheet with that ask (`slug`, once the files are read): "Review ›". A plain check or question is not a link. */
function Requirement({ t, r, slug, kind }: { t: TaskData; r: TaskRequirement; slug?: string; kind?: 'mail' | 'rules' | 'file' }) {
  const { session, state } = useOpening();
  const cells = (
    <>
      <ReqMark r={r} />
      <span className="dt-text">
        {kind && <Icon name={kind} className="dt-kind" />}
        {r.line}
      </span>
      <span className="dt-end">{isActor(r.who) ? <Face id={r.who} /> : null}</span>
      {slug && <span className="dt-go">Review ›</span>}
    </>
  );
  if (slug)
    return (
      <Go to={tabAddress(t, slug)} search={{ ask: r.requirement_id, session }} state={state} className="dt-line is-link" title={r.line}>
        {cells}
      </Go>
    );
  return <div className="dt-line">{cells}</div>;
}

/** What is finished, folded into one row on the section's grid: "2 met ›", "1 done ›". */
function MoreRow({ open, label, onToggle }: { open: boolean; label: string; onToggle: () => void }) {
  return (
    <button type="button" className="dt-line dt-more" aria-expanded={open} onClick={onToggle}>
      <span className="dt-mark" />
      <span className="dt-text">
        {label}
        <Icon name="chevron" className={open ? 'is-open' : undefined} />
      </span>
    </button>
  );
}

const plus = (label: string, onClick: () => void) => <IconButton icon="plus" label={label} size="sm" quiet onClick={onClick} />;

function Tasks({ name, rows, adding, onAdd, children }: { name: string; rows: Linked[]; adding: boolean; onAdd: () => void; children: ReactNode }) {
  if (!rows.length && !adding) return null;
  return (
    <Section name={name} count={rows.length || undefined} actions={plus('Add a task', onAdd)} open={adding || undefined}>
      {rows.map((t) => (
        <TaskLine key={t.id} t={t} />
      ))}
      {adding && children}
    </Section>
  );
}

/** Paid shots whose outcome is unknown (backend/paid_renders.py): the card waits on its person to mark them reconciled. */
const isShots = (w: { requirement_id: string | null } | null | undefined) => !!w?.requirement_id?.startsWith('paid_render:');
/** The shots in batches of 50, the most one Mark reconciled sends. */
const batches = <T,>(all: T[]) => Array.from({ length: Math.ceil(all.length / 50) }, (_, i) => all.slice(i * 50, i * 50 + 50));

/** Mark reconciled: busy until the server answers, a refusal in a toast. */
function Reconcile({ task, keys }: { task: string; keys: string[] }) {
  const [busy, setBusy] = useState(false);
  const mark = async () => {
    setBusy(true);
    const r = await run('task.reconcileShots', { task, shots: keys }, { via: 'click' });
    setBusy(false);
    if (!r.ok) toast(failedToast(r));
  };
  return (
    <button type="button" className="dt-act" disabled={busy} aria-busy={busy} onClick={() => void mark()}>
      Mark reconciled
    </button>
  );
}

/** Someone on the task: their face and full name, the name opening their page. */
function Person({ id }: { id: string | null | undefined }) {
  const actor = useActorIdentity(id);
  if (!id) return <small>None</small>;
  return (
    <span className="dt-person">
      <Face id={id} decorative />
      {actor ? (
        <Link className="dt-name" href={whoHref(actor)}>
          {actor.name}
        </Link>
      ) : (
        <NameOf id={id} />
      )}
    </span>
  );
}

/** Each role on the task, "QA Agent (QA), You (approver)": the role's people, each with its name. A named role shows
    whoever holds it; the plain `human` role says nothing more of the owner or the requester, whom the lines above
    name, so it is left out for them. */
function Roles({ t }: { t: TaskData }) {
  const nameOf = useNames();
  const me = useQuery(meQuery).data?.id;
  const people = Object.entries(t.roles ?? {})
    .flatMap(([role, ids]) => ids.map((id) => ({ role, id })))
    .filter(({ role, id }) => role !== 'human' || (id !== t.owner_id && id !== t.requester_id));
  if (!people.length) return null;
  return (
    <Kv k="Roles" wide>
      <span className="dt-roles">
        {people.map(({ role, id }, i) => (
          <span key={`${role}:${id}`}>
            {i > 0 && ', '}
            {id === me ? 'You' : nameOf(id)} ({role.replace(/-/g, ' ')})
          </span>
        ))}
      </span>
    </Kv>
  );
}

function DueEdit({ t, onDone }: { t: TaskData; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const save = async (due: string | null) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    try {
      const err = await saved('task.setDue', { task: t.id, due });
      if (err) toast({ text: err, kind: 'failed' });
      else onDone();
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };
  return (
    <span className="dt-in is-row">
      <DatePick
        label="Due"
        labelHidden
        withTime={false}
        autoFocus
        disabled={busy}
        value={t.due_at ? new Date(t.due_at) : null}
        onValueChange={(d) => void save(day(d))}
      />
      {t.due_at && (
        <button type="button" className="dt-act" disabled={busy} aria-busy={busy} onClick={() => void save(null)}>
          Clear
        </button>
      )}
      <button type="button" className="dt-act" disabled={busy} onClick={onDone}>
        Cancel
      </button>
    </span>
  );
}

/** A page, a file or an email of the task in Details' gallery: it opens in the preview sheet over Comments. */
function ThingRow({ t, x }: { t: TaskData; x: Tab }) {
  const { session, state } = useOpening();
  return (
    <Go to={tabAddress(t, x.slug)} search={{ session }} state={state} className="row dt-file" title={x.label}>
      <span className="row-mark">
        <Icon name={kindOf(x)} />
      </span>
      <span className="row-title">{x.label}</span>
      <span className="row-stage">{x.doc && x.doc.version > 1 ? `v${x.doc.version}` : x.file && x.file.current_version > 1 ? `v${x.file.current_version}` : ''}</span>
      <span className="dt-state">{x.mark === 'ask' ? <FlowMark size={8} /> : x.mark === 'ok' ? <Icon name="check" label="Approved" /> : null}</span>
      <span className="row-age" />
    </Go>
  );
}

const paragraphs = (text: string) => text.split(/\n\s*\n/).filter((p) => p.trim());

/** Pages and files shows this many of its newest before "Show all": what waits on the reader comes first regardless. */
const THINGS_SHOWN = 8;
/** When a page or a file last changed: its newest version's time ('' when it has none, kept in its place). */
const changedAt = (x: Tab) => (x.doc?.versions ?? []).map((v) => v.at).concat((x.file?.versions ?? []).map((v) => v.created_at)).sort().at(-1) ?? '';
/** Pages and files folded: its first two names, then how many more ("QA report v4, spec.md, +6"). */
const thingsLine = (things: Tab[], more: number) => [...things.slice(0, 2).map((x) => x.label), ...(more > 0 ? [`+${more}`] : [])].join(', ');

export interface DetailsProps {
  t: TaskData;
  /** The new line open now, from Add or a section's +. */
  adding?: Adding | null;
  /** The task's pages, files and emails (useTabs): Pages and files counts them, and each opens in the preview sheet. */
  things?: Tab[];
  onAdding?: (what: Adding | null) => void;
  /** Stage is a fact here (the task modal, whose head is the title alone); a page with the crumb in its head leaves it out. */
  stage?: boolean;
}

/** Done when: what the task needs to leave its stage, as a checklist with its progress ("0 of 1") and a quiet +. */
function DoneWhen({ t, met, total, onAsk, children }: { t: TaskData; met: number; total: number; onAsk: () => void; children: ReactNode }) {
  return (
    <section className="stage dt-done" aria-label="Done when" data-target={`task-leave:${t.id}`}>
      <div className="dt-done-head">
        <h2 className="dt-done-name">Done when</h2>
        {total > 0 && (
          <>
            <span className="dt-bar" role="progressbar" aria-label="Done when" aria-valuemin={0} aria-valuemax={total} aria-valuenow={met}>
              <span style={{ transform: `scaleX(${met / total})` }} />
            </span>
            <span className="dt-done-n">{`${met} of ${total}`}</span>
          </>
        )}
        {total === 0 && <span className="grow" />}
        {plus('Ask someone', onAsk)}
      </div>
      {children}
    </section>
  );
}

export function Details({ t, adding = null, onAdding = () => undefined, things = [], stage = false }: DetailsProps) {
  const files = useQuery(taskFilesQuery(t.id));
  const criteria = t.acceptance_criteria ?? [];
  const leave = t.to_leave ?? [];
  const shots = t.waits?.find(isShots);
  const left = leave.filter((r) => !r.met);
  const met = leave.filter((r) => r.met);
  const kids: Linked[] = t.children.map((c) => ({ id: c.id, title: c.title, owner: c.owner_id, stage: c.stage, done: c.status !== 'open' }));
  const open = kids.filter((k) => !k.done);
  const fin = kids.filter((k) => k.done);
  // A task can be linked in several ways, such as a parent that also blocks this task.
  const relations = new Map(Object.values(t.relations ?? {}).flat().map((link) => [link.id, link]));
  const related = [...relations.values()].map((x) => ({ id: x.id, title: x.title, number: x.number, owner: x.owner_id, stage: x.stage, done: x.status !== 'open' }));
  const code = (t.inputs ?? []).filter((x) => x.kind === 'pr');
  // Pages and files: its pictures and videos as a strip, then what waits on the reader, then the newest of the rest
  const media = mediaOf(files.data);
  const gallery = things.length + media.length;
  // (the newest few of the rest, in the order the tabs keep: the stage's pages, its Markdown files, its other files)
  const asks = things.filter((x) => x.mark === 'ask');
  const rest = things.filter((x) => x.mark !== 'ask');
  const newest = new Set([...rest].sort((x, y) => changedAt(y).localeCompare(changedAt(x))).slice(0, THINGS_SHOWN));
  const [allThings, setAllThings] = useState(false);
  const shownThings = [...asks, ...(allThings ? rest : rest.filter((x) => newest.has(x)))];
  const [metOpen, setMetOpen] = useState(false);
  const [finOpen, setFinOpen] = useState(false);
  // the tags written before the title, as labels; its own tags are edited under Facts
  const labels = titleTags(t.title);
  const me = useQuery(meQuery).data?.id;
  const web = (t.links ?? []).filter((l) => l.kind !== 'pr' && l.kind !== 'session');
  const details = tabAddress(t, DETAILS);
  const end = () => onAdding(null);
  const navigate = useNavigate();
  // a phone's head keeps the crumb, which Tico's flights point at; on a computer they point at Stage here
  const cards = useCards();
  // Links starts folded, with the record; a link being added opens it, and it stays open to show the new row.
  const [linksOpen, setLinksOpen] = useState(false);
  if (adding === 'link' && !linksOpen) setLinksOpen(true);

  /** A task named by its number, for Blocked by, Blocks and Related. */
  const relating = (kind: 'depends_on' | 'blocks' | 'related') => (
    <NewLine>
      <Inline label="Task number" placeholder="Task number" onSave={(other) => saved('task.relate', { task: t.id, other, kind })} onEnd={end} />
    </NewLine>
  );
  /** A requirement's row: about a page, a file or an email, it opens that in the preview sheet once the files are read. */
  const requirement = (r: TaskRequirement) => {
    const slug = previewed(r) && files.data ? reviewSlug(t, r, things, files.data) : undefined;
    const kind = emailOf(r) ? 'mail' : slug ? kindOf(things.find((x) => x.slug === slug)) : undefined;
    return <Requirement key={r.requirement_id} t={t} r={r} slug={slug} kind={kind} />;
  };

  return (
    <PageBody className="dt">
      {/* a synced Jira or Linear issue that waits on a person: held, both changed, unsure, refused, paused */}
      <SyncBanners task={t.id} pipeline={t.pipeline_id ?? ''} links={web} />
      {criteria.length > 0 && (
        <Section name="Done looks like" count={criteria.length}>
          {criteria.map((c, i) => (
            <div key={i} className="dt-line">
              <Mark met={false} />
              <span className="dt-text">{c}</span>
            </div>
          ))}
        </Section>
      )}

      {/* where it stands now: no head of its own, one fact a row */}
      <section className="stage dt-now" aria-label="Now">
        <div className="dt-props">
          <div className="dt-kv" data-target={`task-owner-line:${t.id}`}>
            <span className="dt-k">Owner</span>
            <span className="dt-v">
              <Person id={t.owner_id} />
              <OwnerMenu t={t} trigger={<IconButton icon="people" label="Give it to someone else" size="sm" quiet />} />
            </span>
          </div>
          <Kv k="Requester">
            {t.requester_id === me ? (
              <span className="dt-person">
                <Face id={me} decorative />
                You
              </span>
            ) : (
              <Person id={t.requester_id} />
            )}
          </Kv>
          {/* the person in charge: the owner is often the stage's agent (QA Owner), the assignee the human it serves */}
          {t.assignee_id && t.assignee_id !== t.owner_id && (
            <Kv k="Assignee" target={`task-assignee:${t.id}`}>
              {t.assignee_id === me ? (
                <span className="dt-person">
                  <Face id={me} decorative />
                  You
                </span>
              ) : (
                <Person id={t.assignee_id} />
              )}
            </Kv>
          )}
          {t.origin_thread && (
            <Kv k="From" target={`task-origin:${t.id}`}>
              <button type="button" className="dt-act" onClick={() => writePref(OPEN_THREAD_KEY, t.origin_thread!.id)}>
                {t.origin_thread.title || 'Your Assistant chat'}
              </button>
            </Kv>
          )}
          {stage && (
            <Kv k="Stage">
              <StageButton t={t} target={!cards} />
            </Kv>
          )}
          <EditKv
            k="Due"
            target={`task-due:${t.id}`}
            value={t.due_at ? <DateText at={t.due_at} /> : <small>None</small>}
            edit={(done) => <DueEdit t={t} onDone={done} />}
          />
          {t.turn && !isShots(t.turn) && !repeatsOwner(t, t.turn) && (
            <Kv k="Waiting on">
              <WaitOn t={t} turn={t.turn} />
            </Kv>
          )}
          {shots && (
            <Kv k="Waiting on" target={`task-shots:${t.id}`}>
              {shots.who && <Face id={shots.who} />}
              <small>{shots.line}</small>
            </Kv>
          )}
          <Roles t={t} />
          {labels.length > 0 && (
            <Kv k="Labels" wide>
              {labels.map((l) => (
                <Pill key={l}>{l}</Pill>
              ))}
            </Kv>
          )}
          <Sessions t={t} />
          <Kv k="Opened">
            <DateText at={t.created_at} />
          </Kv>
          {/* Each batch the button sends (the server takes 50 keys at most), with every shot's full name it marks. */}
          {batches(shots?.shots ?? []).map((batch) => (
            <Kv key={batch[0]!.key} k="" wide>
              <small>{batch.map((s) => s.name || s.key).join(', ')}</small>
              {t.can_comment && <Reconcile task={t.id} keys={batch.map((s) => s.key)} />}
            </Kv>
          ))}
        </div>
      </section>

      {(leave.length > 0 || adding === 'ask') && (
        <DoneWhen t={t} met={met.length} total={leave.length} onAsk={() => onAdding('ask')}>
          {left.map(requirement)}
          {adding === 'ask' && <AskLine t={t} onEnd={end} />}
          {met.length > 0 && <MoreRow open={metOpen} label={`${met.length} met`} onToggle={() => setMetOpen(!metOpen)} />}
          {metOpen && met.map(requirement)}
        </DoneWhen>
      )}

      <Tasks
        name="Blocked by"
        rows={(t.blocked_by ?? []).filter((b) => b.id).map((b) => ({ id: b.id as string, title: b.title || b.label || `#${b.number}`, number: b.number }))}
        adding={adding === 'depends_on'}
        onAdd={() => onAdding('depends_on')}
      >
        {relating('depends_on')}
      </Tasks>
      <Tasks
        name="Blocks"
        rows={(t.blocks ?? []).map((b) => ({ id: b.id, title: b.label || `#${b.number}`, number: b.number }))}
        adding={adding === 'blocks'}
        onAdd={() => onAdding('blocks')}
      >
        {relating('blocks')}
      </Tasks>
      <Tasks name="Related" rows={related} adding={adding === 'related'} onAdd={() => onAdding('related')}>
        {relating('related')}
      </Tasks>

      {(kids.length > 0 || adding === 'subtask') && (
        <Section
          name="Subtasks"
          count={kids.length || undefined}
          actions={plus('New subtask', () => onAdding('subtask'))}
          open={adding === 'subtask' || undefined}
          target={`task-subtasks:${t.id}`}
        >
          {open.map((k) => (
            <TaskLine key={k.id} t={k} />
          ))}
          {adding === 'subtask' && (
            <NewLine>
              <Inline label="Subtask" placeholder="What needs doing" onSave={(title) => saved('task.subtask', { task: t.id, title, ...(t.owner_id && { owner: t.owner_id }) })} onEnd={end} />
            </NewLine>
          )}
          {fin.length > 0 && <MoreRow open={finOpen} label={`${fin.length} done`} onToggle={() => setFinOpen(!finOpen)} />}
          {finOpen &&
            fin.map((k) => (
              <TaskLine key={k.id} t={k} />
            ))}
        </Section>
      )}

      {code.length > 0 && (
        <Section name="Code" count={code.length}>
          {code.map((c, i) => (
            <a key={c.ref ?? i} className="row dt-link" href={c.url ?? undefined} target="_blank" rel="noreferrer" title={c.line}>
              <span className="row-mark">
                <Icon name="link" />
              </span>
              <span className="row-title">{c.line}</span>
              <span className="row-stage">{c.ref ?? ''}</span>
              <span className="row-age" />
            </a>
          ))}
        </Section>
      )}

      {gallery > 0 && (
        <Section
          name="Pages and files"
          count={gallery}
          summary={thingsLine(shownThings, things.length - Math.min(2, things.length))}
          defaultOpen={false}
          actions={plus('Add a file', () => onAdding('page'))}
          target={`task-files:${t.id}`}
        >
          <TaskMedia files={files.data} />
          {shownThings.map((x) => (
            <ThingRow key={x.slug} t={t} x={x} />
          ))}
          {things.length > shownThings.length && <MoreRow open={false} label={`Show all ${things.length}`} onToggle={() => setAllThings(true)} />}
        </Section>
      )}

      {(web.length > 0 || adding === 'link') && (
        <Section name="Links" count={web.length || undefined} actions={plus('Add a link', () => onAdding('link'))} open={linksOpen} onOpenChange={setLinksOpen} target={`task-links:${t.id}`}>
          {web.map((l) => (
            <ContextMenu key={l.id} items={<MenuItem label="Remove" icon="close" onSelect={() => void run('task.removeLink', { task: t.id, link: l.id }, { via: 'click' }).then((r) => r.ok || toast(failedToast(r)))} />}>
              <div className="sync-linkrow">
                <a className="row dt-link" href={l.url} target="_blank" rel="noreferrer" title={l.title || l.url}>
                  <span className="row-mark">
                    <Icon name="link" />
                  </span>
                  <span className="row-title">{l.title || l.url}</span>
                  <span className="row-stage">{domainOf(l.url)}</span>
                  {l.created_at ? <Ago at={l.created_at} className="row-age" /> : <span className="row-age" />}
                </a>
                {/* Jira and Linear issues: two-way sync of the title and status (features/sync) */}
                <LinkSync task={t.id} pipeline={t.pipeline_id ?? ''} link={l} />
              </div>
            </ContextMenu>
          ))}
          {adding === 'link' && (
            <NewLine>
              <Inline label="Link" placeholder="https://" onSave={(url) => saved('task.link', { task: t.id, url: url.trim() })} onEnd={end} />
            </NewLine>
          )}
        </Section>
      )}

      <Meetings t={t} />
      <Facts t={t} />
      {adding === 'page' && (
        <NewPage task={t.id} onClose={end} onSaved={(file) => void navigate({ to: details as never, search: { file } as never })} />
      )}
    </PageBody>
  );
}

/** The record, at the foot: one quiet line (its number, Facts ›) that opens into the properties' grid with every fact. */
function Facts({ t }: { t: TaskData }) {
  const [open, setOpen] = useState(false);
  const request = t.request?.text || t.body || '';
  return (
    <section className={open ? 'stage dt-facts is-open' : 'stage dt-facts'} aria-label="Facts">
      <div className="dt-foot">
        <span>{t.label || (t.number != null ? `#${t.number}` : t.id)}</span>
        <span className="grow" />
        <button type="button" className="dt-foot-open" aria-expanded={open} onClick={() => setOpen(!open)}>
          Facts
          <Icon name="chevron" />
        </button>
      </div>
      {open && (
        <div className="dt-props">
          <Kv k="Number">{t.label || (t.number != null ? `#${t.number}` : t.id)}</Kv>
          <WaitFact t={t} />
          <EditKv
            k="Part of"
            label="Part of"
            target={`task-parent:${t.id}`}
            value={t.parent ? <span>{t.parent.title}</span> : <small>None</small>}
            edit={(done) => <Inline label="Part of" placeholder="Task number" onSave={(parent) => saved('task.subtask', { task: parent, subtask: t.id })} onEnd={done} />}
          />
          <SizeFact t={t} />
          <EditKv
            k="Tags"
            target={`task-tags:${t.id}`}
            value={t.labels.length ? t.labels.map((l) => <Pill key={l}>{l}</Pill>) : <small>None</small>}
            edit={(done) => (
              <Inline label="Tags" initial={t.labels.join(', ')} placeholder="bug, checkout" onSave={(text) => saved('task.tag', { task: t.id, labels: tagsOf(text) })} onEnd={done} />
            )}
          />
          <MoreFacts t={t} />
          <PublicFacts t={t} />
          {request && (
            <div className="dt-kv is-wide">
              <span className="dt-k">Asked</span>
              <div className="dt-v dt-desc">
                {paragraphs(request).map((p, i) => (
                  <p key={i}>{p}</p>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

/** Details' one control of its own (more.js addBtn): what a task can be given, so a section not drawn yet has a way in. */
export function AddMenu({ onAdding }: { onAdding: (what: Adding) => void }) {
  return (
    <Menu
      trigger={
        <button className="tv-ver tv-add" type="button">
          <Icon name="plus" />
          Add
        </button>
      }
    >
      <MenuItem label="Subtask" onSelect={() => onAdding('subtask')} />
      <MenuItem label="Blocked by" onSelect={() => onAdding('depends_on')} />
      <MenuItem label="Blocks" onSelect={() => onAdding('blocks')} />
      <MenuItem label="Related task" onSelect={() => onAdding('related')} />
      <MenuRule />
      <MenuItem label="Ask someone" onSelect={() => onAdding('ask')} />
      <MenuRule />
      <MenuItem label="Link" onSelect={() => onAdding('link')} />
      <MenuItem label="File or page" onSelect={() => onAdding('page')} />
    </Menu>
  );
}
