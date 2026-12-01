import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { run } from '@/actions/run';
import type { NeedsYouItem } from '@/api/schema';
import { directoryQuery, queryClient } from '@/data';
import { flowCountQuery, flowQuery, pausedOf } from '@/features/tasks/routing';
import { pauseQuery, whoHref } from '@/features/team/routing';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { AskCard, type AskCardProps } from './AskCard';
import { companyPauseQuery, declineAccess, grantAccess, grantKeyDrop, resumeCompany, saveKey, type AccessAnswer, type KeyDropAnswer } from './queries';
import { fixHref } from './StatusLine';

/* What waits on the person without a task (master plan P1): an agent's access request, a key card and the Tools owner's
   key-drop proposal, each in the one ask card with its own body. The server checks again on every press and settles
   every copy of it; the card leaves Needs you once its answer is taken, and says in place why one was refused. */

const LEVEL = { read: 'Read', read_write: 'Read and write' } as const;

/** What a request's frame draws: AskCard's own props. */
type FrameProps = Pick<AskCardProps, 'name' | 'note' | 'who' | 'label' | 'target' | 'whole' | 'error' | 'actions' | 'children'>;

/** A request inside its ask sheet (For you's, tasks/AskSheet): the sheet's head already says who asks and what (an
    access request's level too, requestTitle), so the frame is the body, what went wrong, then the buttons at the
    sheet's foot. */
function SheetFrame({ error, actions, children }: FrameProps) {
  return (
    <>
      {children}
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
      {actions && <div className="modal-row">{actions}</div>}
    </>
  );
}

/** Where a request draws: its card (Tools), or For you's ask sheet, which has its own words for the buttons. */
type Where = { Frame: (p: FrameProps) => ReactNode; sheet: boolean };
const CARD: Where = { Frame: AskCard, sheet: false };
const SHEET: Where = { Frame: SheetFrame, sheet: true };

/** The refusal's own words, else a plain one. */
const said = (err: unknown) => (err instanceof Error && err.message) || 'Not saved';

/** One press: the work, its toast once taken, or the refusal in the card. Returns the promise, so the button is busy. */
function useOnce(setError: (s: string) => void) {
  return <T,>(work: () => Promise<T>, done: string | ((out: T) => string | { text: string; name: string }), name: string) => async () => {
    setError('');
    try {
      const out = await work();
      const said = typeof done === 'string' ? done : done(out);
      toast(typeof said === 'string' ? { text: said, name } : said);
    } catch (err) {
      setError(said(err));
    }
  };
}

/** A grant the server answered with the request still open (it could not be given yet): said in the card, which stays. */
const NOT_YET = 'The grant didn’t take effect yet';
const taken = async (out: Promise<AccessAnswer>) => {
  const answer = await out;
  if (answer.state === 'open') throw new Error(NOT_YET);
  return answer;
};

/** Rows named as the card names them: one key and its tool, or how many. */
const keysName = (rows: readonly { key: string; tool_name: string }[]) =>
  rows.length === 1 ? `${rows[0]?.key} for ${rows[0]?.tool_name}` : `${rows.length} keys`;

/** What a key proposal's Grant says happened, from its answer: the rows granted, and how many failed their check. */
export function keyDropDone(out: KeyDropAnswer): { text: string; name: string } {
  if (out.state !== 'granted') return { text: 'Not granted yet', name: keysName(out.rows) };
  const failed = (out.results ?? []).filter((r) => !r.ok).length;
  return { text: failed ? `Granted, ${failed} not connected` : 'Granted', name: keysName(out.rows) };
}

/** What the access request's answer says happened: the server's state and level, which may be someone else's. */
export function accessDone(pressed: 'grant' | 'decline', out: AccessAnswer): string {
  if (out.state === 'declined') return pressed === 'decline' ? 'Declined' : 'Declined by someone else';
  if (out.state === 'granted') {
    if (pressed === 'decline') return 'Granted by someone else';
    return out.level === 'read' ? 'Granted read only' : 'Granted';
  }
  return 'Closed';
}

/** An agent asks for a level on a tool or a repository: Grant, Read only (when it asked for write) or Decline. */
function AccessCard({ it, a, at: { Frame, sheet } }: { it: NeedsYouItem; a: NonNullable<NeedsYouItem['access']>; at: Where }) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const answer = useOnce(setError);
  // One answer at a time: while one is with the server, every button of the card waits.
  const once: typeof answer = (...args) => {
    const run = answer(...args);
    return async () => {
      setBusy(true);
      try {
        await run();
      } finally {
        setBusy(false);
      }
    };
  };
  const name = `${a.subject_name} asks for ${a.resource_name}`;
  return (
    <Frame
      name={name}
      note={LEVEL[a.level]}
      who={a.subject}
      label="Access request"
      target={`request:${it.id}`}
      whole
      error={error}
      actions={
        <>
          <Button disabled={busy} onClick={once(() => taken(declineAccess(it.id, a.id)), (out) => accessDone('decline', out), a.resource_name)}>
            {sheet ? 'Deny' : 'Decline'}
          </Button>
          {a.level === 'read_write' && (
            <Button disabled={busy} onClick={once(() => taken(grantAccess(it.id, a.id, 'read')), (out) => accessDone('grant', out), a.resource_name)}>
              Read only
            </Button>
          )}
          <Button variant="primary" disabled={busy} onClick={once(() => taken(grantAccess(it.id, a.id)), (out) => accessDone('grant', out), a.resource_name)}>
            Grant
          </Button>
        </>
      }
    >
      {a.why && <p className="askcard-what">{a.why}</p>}
    </Frame>
  );
}

/** A key card (a replacement key, Reconnect): the key typed here goes to the server alone. The field is left to the
    browser: the key is never kept in React's state or the field's `value` attribute, only read from the field as Save
    sends it, and the field is emptied then and when the card goes. */
function KeyCard({ it, k, at: { Frame, sheet } }: { it: NeedsYouItem; k: NonNullable<NeedsYouItem['key']>; at: Where }) {
  const [error, setError] = useState('');
  const [typed, setTyped] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const once = useOnce(setError);
  useEffect(() => {
    const el = field.current;
    return () => {
      if (el) el.value = '';
    };
  }, []);
  const save = () => {
    const el = field.current;
    const value = el?.value.trim() ?? '';
    if (el) el.value = '';
    setTyped(false);
    return once(() => saveKey(it.id, k.id, value), 'Saved', k.label || k.env)();
  };
  return (
    <Frame
      name={k.title}
      who={it.from_id}
      label="Key"
      target={`request:${it.id}`}
      whole
      error={error}
      actions={
        <Button variant="primary" disabled={!typed} onClick={save}>
          {sheet ? 'Save key securely' : 'Save'}
        </Button>
      }
    >
      {sheet && k.label && <p className="askcard-what">For {k.label}</p>}
      <label className="askcard-field">
        <span>Key</span>
        <input ref={field} type="password" autoComplete="off" spellCheck={false} placeholder={k.format || undefined} onChange={(e) => setTyped(!!e.currentTarget.value.trim())} />
      </label>
      {k.help_url && (
        <a className="askcard-help" href={k.help_url} target="_blank" rel="noreferrer">
          Where to get one
        </a>
      )}
    </Frame>
  );
}

/** The Tools owner's proposal for keys the person dropped in its chat: each key, its tool, level and agents; the rows
    left ticked are granted. */
function KeyDropCard({ it, d, at: { Frame } }: { it: NeedsYouItem; d: NonNullable<NeedsYouItem['key_drop']>; at: Where }) {
  const [error, setError] = useState('');
  // A row's place on the card (`at`): Needs you leaves out a row whose tool was deleted.
  const [kept, setKept] = useState<ReadonlySet<number>>(() => new Set(d.rows.map((r) => r.at)));
  // Only rows still on the card: one whose tool was deleted since it was drawn leaves the list, and what Grant sends.
  const ticked = d.rows.map((r) => r.at).filter((at) => kept.has(at));
  const once = useOnce(setError);
  const name = keysName(d.rows);
  const flip = (i: number, on: boolean) => setKept((was) => (on ? new Set(was).add(i) : new Set([...was].filter((x) => x !== i))));
  return (
    <Frame
      name={name}
      who={it.from_id}
      label="Key proposal"
      target={`request:${it.id}`}
      whole
      error={error}
      actions={
        <Button variant="primary" disabled={!ticked.length} onClick={once(() => grantKeyDrop(it.id, d.message_id, ticked, d.losses), keyDropDone, name)}>
          Grant selected
        </Button>
      }
    >
      <div className="askcard-rows">
        {d.rows.map((r, i) => (
          <Checkbox
            key={`${r.key}:${i}`}
            checked={kept.has(r.at)}
            onCheckedChange={(on) => flip(r.at, on)}
            label={
              <span>
                <b>{r.key}</b> → {r.tool_name} · {LEVEL[r.level]} · {r.bots.map((b) => b.name).join(', ')}
                {r.replaces && (
                  <span className="askcard-replaces">
                    Replaces {r.replaces.key}
                    {r.replaces.loses.length > 0 && ` · ${r.replaces.loses.join(', ')} lose access`}
                  </span>
                )}
              </span>
            }
          />
        ))}
      </div>
    </Frame>
  );
}

/** What a company-wide pause says as its line (backend/task_wakes.py COMPANY_PAUSED): every agent it stops shares
    the one row. */
const COMPANY_PAUSED = 'The company is paused';

/** Read Needs you and its count again, and wait for both: what confirms an answer took the row out. */
const readNeedsYouAgain = () => Promise.all([flowQuery, flowCountQuery].map(({ queryKey }) => queryClient.invalidateQueries({ queryKey, exact: true })));

/** One Resume: busy, and kept where it is whatever the reads it changes show meanwhile, from the press until the
    server has taken it and Needs you has been read again. */
function useResume(work: () => Promise<unknown>) {
  const [resuming, setResuming] = useState(false);
  const press = async () => {
    setResuming(true);
    try {
      const out = await work();
      if (!out || typeof out !== 'object' || (out as { ok?: unknown }).ok !== false) await readNeedsYouAgain();
      return out;
    } finally {
      setResuming(false);
    }
  };
  return { resuming, press };
}

/** An agent that cannot run (Needs you `paused`): why, and how many of the person's tasks wait on it. The company's
    own pause (one row for every agent it stops, with no page that fixes it): Resume for the owner and admins, who
    alone may lift it. Else Resume when the agent itself is paused and the person may resume it; else the page that
    fixes the cause (its computer, billing); else the agent's own page. Resume stays busy until Needs you is read
    again, which takes the row out. */
function PausedCard({ it, at: { Frame } }: { it: NeedsYouItem; at: Where }) {
  const { bots, task_ids } = pausedOf(it);
  const fix = fixHref(it.href);
  const company = !fix && (bots.length > 1 || it.line === COMPANY_PAUSED);
  const one = !company && bots.length === 1 ? bots[0] : undefined;
  const actor = useQuery({ ...directoryQuery, select: (d) => (one ? d.byId[one] : undefined) }).data;
  // as its pages and its pause route name it: its slug, else its bot id
  const slug = one ? (actor?.slug ?? one.slice(one.indexOf(':') + 1)) : undefined;
  const pause = useQuery({ ...pauseQuery(slug ?? ''), enabled: !!slug });
  const held = useQuery({ ...companyPauseQuery, enabled: company });
  const agent = useResume(() => (slug ? run('agents.resume', { slug }, { via: 'click' }) : Promise.resolve(undefined)));
  const whole = useResume(resumeCompany);
  const n = task_ids.length;
  const resumeButton = (r: ReturnType<typeof useResume>) => (
    <Button variant="primary" busy={r.resuming} onClick={r.press}>
      Resume
    </Button>
  );
  const actions = company ? (
    held.data?.can_control || whole.resuming ? resumeButton(whole) : undefined
  ) : (pause.data?.state === 'paused' && pause.data.can_control !== false) || agent.resuming ? (
    resumeButton(agent)
  ) : fix ? (
    <Link className="btn btn-primary" href={fix}>
      Open settings
    </Link>
  ) : one && actor ? (
    <Link className="btn" href={whoHref(actor)}>
      Open {actor.name}
    </Link>
  ) : undefined;
  return (
    <Frame name={it.line} who={one ?? it.from_id} label="Paused agent" target={`request:${it.id}`} whole actions={actions}>
      <p className="askcard-what">{n === 1 ? '1 task waits on it' : `${n} tasks wait on it`}</p>
      {company && held.data && !held.data.can_control && <p className="askcard-what">The owner or an admin can resume the company</p>}
    </Frame>
  );
}

/** A request's card, by its kind; nothing for a kind it does not know. `sheet`: drawn in For you's ask sheet. */
export function RequestCard({ it, sheet = false }: { it: NeedsYouItem; sheet?: boolean }) {
  const at = sheet ? SHEET : CARD;
  if (it.kind === 'access' && it.access) return <AccessCard it={it} a={it.access} at={at} />;
  if (it.kind === 'key' && it.key) return <KeyCard it={it} k={it.key} at={at} />;
  if (it.kind === 'key_drop' && it.key_drop) return <KeyDropCard it={it} d={it.key_drop} at={at} />;
  if (it.kind === 'paused') return <PausedCard it={it} at={at} />;
  return null;
}

/** What a request asks, in a few words: the head of its sheet and its For you row. */
export function requestTitle(it: NeedsYouItem): string {
  if (it.kind === 'access' && it.access) return `${LEVEL[it.access.level]} access to ${it.access.resource_name}`;
  if (it.kind === 'key' && it.key) return it.key.title;
  if (it.kind === 'key_drop' && it.key_drop) return `Grant ${keysName(it.key_drop.rows)}`;
  return it.line;
}

/** Who asks: an access request's agent, a key's, the Tools owner's proposal; a paused item's agent when it is one. */
export function requestFrom(it: NeedsYouItem): string | null {
  const { bots } = pausedOf(it);
  return it.from_id ?? (bots.length === 1 ? (bots[0] ?? null) : null);
}
