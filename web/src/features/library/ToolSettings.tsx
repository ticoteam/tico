import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { reasonIn, refusal, run } from '@/actions';
import type { MailboxDetail } from '@/api/schema';
import { copyText } from '@/lib/clipboard';
import { useIdentities } from '@/data';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { Row } from '@/kit/Row';
import { Select } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { press, when, Foot, useGo } from './parts';
import { Confirm } from './ToolDialogs';
import {
  agentSendingQuery,
  googleQuery,
  inboxesQuery,
  intakeQuery,
  legalMailQuery,
  letterGrantsQuery,
  lettersSettingsQuery,
  myGoogleQuery,
  numberRequestsQuery,
  postalAddressesQuery,
  sendingQuery,
  sharedInbox,
  type GoogleOAuthApp,
  type GoogleState,
  type MailMay,
  type NumberRequest,
  type SendPolicy,
  type SharedInbox,
} from './queries';
import { faultHides } from '@/pagekinds';
import { AddSomeone, ReadFault, toolHref, useAdmin, WhoRow } from './ToolShell';

/* The company's settings for Email, Texts and Letters (the old Tools › Settings, ui/app/inboxes-*.ts), as the facts
   and controls of the tool they belong to: Google is how Email connects and what agents may do and send is what it
   can do; number requests are how a number connects; the letters' rules are what the mailing address can do. A
   secret typed here (a Workspace key, a connection code) or shown here (a setup command) lives in component state. */

export const words = (list: readonly (readonly [string, string])[]) => list.map(([value, label]) => ({ value, label }));
const wordOf = (list: readonly (readonly [string, string])[], v: string | null | undefined) => list.find(([k]) => k === v)?.[1] ?? '';

/* ---------------------------------------------------------------- Email: what agents may do in Google */

const MAY: [keyof MailMay, string][] = [
  ['organize_mail', 'Organize mail'],
  ['send_mail', 'Send mail'],
  ['change_calendar', 'Change the calendar'],
];

/** Reading is always on; the rest an admin turns on or off for the whole company. Others see the mailbox's own. */
export function MayFacts({ may }: { may?: MailboxDetail['may'] }) {
  const google = useQuery(googleQuery);
  const admin = useAdmin();
  const now = google.data?.permissions;
  const editable = admin && !!now;
  const own = may && { organize_mail: !!may.organize, send_mail: !!may.send, change_calendar: !!may.change_calendar };
  const shown = editable ? now : (own ?? now);
  if (!shown) return null;
  return (
    <Facts>
      <LabelValue label="Read mail">Yes</LabelValue>
      {MAY.map(([k, label]) => (
        <LabelValue key={k} label={label}>
          {editable ? (
            <Switch label={label} labelHidden checked={shown[k]} onCheckedChange={(on) => void press('tools.setMailMay', { ...now, [k]: on }, 'Not saved')} />
          ) : shown[k] ? (
            'Yes'
          ) : (
            'No'
          )}
        </LabelValue>
      ))}
    </Facts>
  );
}

/* ---------------------------------------------------------------- Email: the Google connection */

const KEY_STATE: Record<string, string> = { connected: 'Connected', pending: 'Waits for Google', failing: 'Failing' };
/** The person's own sign-in as the server keeps it (backend/google_connect.py `view`). */
const MY_STATE: Record<string, string> = { connected: 'Connected', finishing: 'Connecting', signing_in: 'Sign-in not finished', failed: 'Failed', none: 'Not connected' };
export const CLOUD_SHELL = 'https://shell.cloud.google.com/';
/** How often the setup wizard reads the Google state while the command it showed has not sent its key yet. */
export const KEY_POLL_MS = 3000;

const domainOf = (mailbox: string | null | undefined) => mailbox?.split('@')[1]?.toLowerCase() ?? '';
/** The key Google has not allowed yet: a first key (the server's `workspace` while none is active), or a replacement. */
const waitingKey = (g: GoogleState) => g.pending ?? (g.workspace?.status === 'pending' ? g.workspace : null);

/** How Email connects: the Workspace key (company) and the person's own Google sign-in. The next step is a button on
    its line (connect, continue setup, check a failing key); everything else is in the ⋯. */
export function useGoogle() {
  const google = useQuery(googleQuery);
  const mine = useQuery(myGoogleQuery);
  const [dialog, setDialog] = useState<'setup' | 'key' | 'oauth' | 'disconnect' | null>(null);
  const g = google.data;
  if (!g) return { facts: null, actions: null };
  const key = g.pending ?? g.workspace;
  const waiting = waitingKey(g);
  const me = mine.data;
  const meOn = me?.status === 'connected' || me?.status === 'finishing';
  // Begun but not finished on Google's page: it can be begun again, or ended with what was connected before it.
  const half = me?.status === 'signing_in';
  const covered = !!g.me?.covered_by_workspace;
  const admin = g.can_admin;
  // The one filled button on the line that needs it: connect, continue, or check a failing key.
  const next = !admin ? null : !key ? 'connect' : waiting ? 'continue' : g.workspace?.status === 'failing' ? 'check' : null;
  const oauthEditable = admin && !!g.oauth && g.oauth.source !== 'env';
  const canConnectMe = !!me?.configured && !meOn && !covered;
  const mailbox = g.me?.mailbox ?? me?.mailbox;
  const ownDomain = domainOf(mailbox);
  const workspaceTrail =
    next === 'connect' ? (
      <Button variant="primary" onClick={() => setDialog('setup')}>
        Connect Workspace
      </Button>
    ) : next === 'continue' ? (
      <Button variant="primary" onClick={() => setDialog('setup')}>
        Continue setup
      </Button>
    ) : next === 'check' ? (
      <Button variant="primary" onClick={() => press('tools.checkGoogle', {}, 'Not checked')}>
        Check
      </Button>
    ) : null;
  const account = () => {
    if (meOn) return MY_STATE[me.status];
    if (covered) return `${mailbox}, covered by Workspace`;
    if (me?.status === 'failed') return me.message || MY_STATE.failed;
    if (half) return MY_STATE.signing_in;
    if (me?.status === 'disconnected' && me.message) return [me.message, me.hint].filter(Boolean).join(' ');
    // An app saved here with no sign-in yet reads as ready, so a save is never taken for one that did not work.
    if (me?.configured) return g.oauth?.source === 'settings' ? 'Ready to sign in' : MY_STATE.none;
    if (key && ownDomain === key.domain) return 'Covered once Workspace connects';
    if (oauthEditable) return 'Needs Google OAuth';
    return admin ? 'Not set up' : 'Ask an admin to connect Workspace or Google OAuth';
  };
  const facts = (
    <Facts>
      <LabelValue label="Workspace" trail={workspaceTrail}>
        {key ? `${key.domain}, ${(KEY_STATE[key.status] ?? key.status).toLowerCase()}` : 'Not connected'}
      </LabelValue>
      {key?.checked_at && <LabelValue label="Checked">{when(key.checked_at)}</LabelValue>}
      {key?.last_error && <LabelValue label="Problem">{key.last_error}</LabelValue>}
      {(me || g.me) && (
        <LabelValue
          label="Your account"
          trail={
            canConnectMe ? (
              <Button variant={next ? 'plain' : 'primary'} onClick={() => press('tools.connectMyGoogle', {}, 'Not connected')}>
                {me.status === 'failed' ? 'Try again' : 'Connect Google'}
              </Button>
            ) : !meOn && !covered && !me?.configured && !(key && ownDomain === key.domain) && oauthEditable ? (
              <Button variant="plain" onClick={() => setDialog('oauth')}>Set up</Button>
            ) : undefined
          }
        >
          {account()}
        </LabelValue>
      )}
    </Facts>
  );
  const actions = (admin || meOn || half) && (
    <>
      <Menu trigger={<IconButton icon="more" label="Google settings" size="sm" />}>
        {admin && key && next !== 'check' && <MenuItem label="Check" onSelect={() => void press('tools.checkGoogle', {}, 'Not checked')} />}
        {admin && key && !waiting && <MenuItem label="Setup command" onSelect={() => setDialog('setup')} />}
        {admin && <MenuItem label={key ? 'Replace key' : 'Upload key'} onSelect={() => setDialog('key')} />}
        {oauthEditable && <MenuItem label="Google OAuth app" onSelect={() => setDialog('oauth')} />}
        {(meOn || half) && <MenuItem label="Disconnect your Google" onSelect={() => void press('tools.disconnectMyGoogle', {}, 'Not disconnected')} />}
        {admin && key && (
          <>
            <MenuRule />
            <MenuItem label="Disconnect Workspace" onSelect={() => setDialog('disconnect')} />
          </>
        )}
      </Menu>
      {dialog === 'setup' && <SetupDialog domain={key?.domain ?? ownDomain} onClose={() => setDialog(null)} />}
      {dialog === 'key' && <KeyDialog domain={key?.domain ?? ownDomain} onClose={() => setDialog(null)} />}
      {dialog === 'oauth' && g.oauth && <OAuthAppDialog app={g.oauth} signedIn={meOn} onClose={() => setDialog(null)} />}
      {dialog === 'disconnect' && key && (
        <Confirm
          title={`Disconnect ${key.domain}?`}
          description="Mailboxes on it stop syncing."
          label="Disconnect"
          onGo={() => press('tools.disconnectGoogle', {}, 'Not disconnected')}
          onClose={() => setDialog(null)}
        />
      )}
    </>
  );
  return { facts, actions };
}

const STEPS = ['Make the key', 'Allow it in Google', 'Check'] as const;

/** Where the wizard is: its three steps, the current one marked. */
function Steps({ at }: { at: 0 | 1 | 2 }) {
  return (
    <ol className="connect-steps" aria-label="Steps">
      {STEPS.map((s, i) => (
        <li key={s} aria-current={i === at ? 'step' : undefined} className={i < at ? 'is-done' : undefined}>
          {s}
        </li>
      ))}
    </ol>
  );
}

/** A value to copy: the setup command, a client ID, a redirect address. `shown`: its label above it. */
function Copyable({ label, value, shown = false }: { label: string; value: string; shown?: boolean }) {
  const block = (
    <div className="connect-cmd" role="group" aria-label={label}>
      <code>{value}</code>
      <IconButton
        icon="copy"
        label={`Copy ${label.toLowerCase()}`}
        size="sm"
        onClick={() => void copyText(value).then((ok) => ok && toast({ text: 'Copied', kind: 'done' }))}
      />
    </div>
  );
  if (!shown) return block;
  return (
    <div className="connect-copy">
      <span className="connect-label" aria-hidden="true">
        {label}
      </span>
      {block}
    </div>
  );
}

/** Connect Workspace, start to end. Step 1 makes a one-time command (its code is shown here once, never kept) to run in
    Cloud Shell, which makes the service account and sends its key here; the wizard reads the Google state until the
    key lands. Steps 2 and 3: allow the key in Google Admin, whose page comes with the client ID and scopes filled in,
    then ask Google whether it works; once it does, Email is connected. Opened while a key waits, it starts at step 2. */
export function SetupDialog({ domain: was, onClose }: { domain: string; onClose: () => void }) {
  const [domain, setDomain] = useState(was);
  const [command, setCommand] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [opened, setOpened] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const google = useQuery({ ...googleQuery, refetchInterval: (q) => (command && !(q.state.data && waitingKey(q.state.data)) ? KEY_POLL_MS : false) });
  const waiting = google.data ? waitingKey(google.data) : null;
  const make = async () => {
    setBusy(true);
    const r = await run('tools.googleSetup', { domain: domain.trim() }, { via: 'click' });
    setBusy(false);
    if (r.ok && typeof r.out === 'string') setCommand(r.out);
    else toast(refusal(r, 'Not made'));
  };
  const check = async () => {
    setBusy(true);
    const r = await run('tools.checkGoogle', {}, { via: 'click' });
    setBusy(false);
    const out = r.out as { ok?: boolean; message?: string } | undefined;
    if (!r.ok) setProblem(reasonIn(r) ?? 'Not checked');
    else if (out?.ok === false) setProblem(out.message || 'Google did not accept it yet');
    else {
      toast({ text: `${waiting?.domain ?? 'Workspace'} connected`, kind: 'done' });
      onClose();
    }
  };
  if (uploading) return <KeyDialog domain={domain.trim()} onClose={() => setUploading(false)} />;
  const close = (o: boolean) => !o && onClose();
  if (waiting) {
    return (
      <Dialog
        open
        onOpenChange={close}
        lead={<Steps at={opened ? 2 : 1} />}
        title={`Allow ${waiting.domain} in Google`}
        description="Google Admin opens with the client ID and scopes filled in: press Authorize there, then check here."
        className="connect"
        actions={
          <>
            <Button onClick={onClose}>Close</Button>
            <Button variant={opened ? 'primary' : 'plain'} busy={busy} onClick={() => void check()}>
              Check connection
            </Button>
            {!opened && (
              <a className="btn btn-fill" href={waiting.delegation_url} target="_blank" rel="noopener noreferrer" onClick={() => setOpened(true)} onAuxClick={() => setOpened(true)}>
                <Icon name="popout" />
                Google Admin
              </a>
            )}
          </>
        }
      >
        <Copyable label="Client ID" value={waiting.client_id} shown />
        {opened && (
          <a className="connect-link" href={waiting.delegation_url} target="_blank" rel="noopener noreferrer">
            Open Google Admin again
          </a>
        )}
        {(problem ?? waiting.last_error) && (
          <p className="connect-problem" role="alert">
            {problem ?? waiting.last_error}
          </p>
        )}
      </Dialog>
    );
  }
  const upload = (
    <Button variant="quiet" onClick={() => setUploading(true)}>
      Upload key
    </Button>
  );
  if (command) {
    return (
      <Dialog
        open
        onOpenChange={close}
        lead={<Steps at={0} />}
        title="Run the setup command"
        description="Paste it in Cloud Shell, signed in as your Google Workspace admin. It makes the key and sends it here. Works once, for 30 minutes."
        className="connect"
        actions={
          <>
            {upload}
            <Button onClick={onClose}>Cancel</Button>
            <a className="btn btn-fill" href={CLOUD_SHELL} target="_blank" rel="noopener noreferrer">
              <Icon name="popout" />
              Cloud Shell
            </a>
          </>
        }
      >
        <Copyable label="Setup command" value={command} />
        <p className="connect-wait" role="status">
          Waiting for the key…
        </p>
      </Dialog>
    );
  }
  return (
    <Dialog
      open
      onOpenChange={close}
      lead={<Steps at={0} />}
      title="Connect Workspace"
      description="Tico makes a one-time command that creates a Google service account for your domain and sends its key here."
      className="connect"
      actions={
        <>
          {upload}
          <Foot onClose={onClose} label="Make command" busy={busy} ready={/\.\w/.test(domain)} onGo={() => void make()} />
        </>
      }
    >
      <Field label="Domain" value={domain} onValueChange={setDomain} placeholder="example.com" autoFocus />
    </Dialog>
  );
}

const isJson = (text: string) => {
  try {
    return typeof JSON.parse(text) === 'object';
  } catch {
    return false;
  }
};

/** The service account's JSON key, sent once and sealed on the server. */
function KeyDialog({ domain: was, onClose }: { domain: string; onClose: () => void }) {
  const [domain, setDomain] = useState(was);
  const [key, setKey] = useState('');
  const [busy, go] = useGo(onClose);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Workspace key"
      actions={
        <Foot onClose={onClose} label="Upload" busy={busy} ready={/\.\w/.test(domain) && isJson(key)} onGo={() => void go('tools.uploadGoogleKey', { domain: domain.trim(), key }, 'Not uploaded')} />
      }
    >
      <Field label="Domain" value={domain} onValueChange={setDomain} placeholder="example.com" />
      <Field label="Key (JSON)" value={key} onValueChange={setKey} area autoFocus />
    </Dialog>
  );
}

/** The Google OAuth app people sign in with when no Workspace key covers their mail: its client ID and secret (the
    secret typed here only, sealed on the server), and the redirect address to give it in Google Cloud. A save says so,
    with the next step when the person has not signed in with Google yet. */
export function OAuthAppDialog({ app, signedIn = false, onClose }: { app: GoogleOAuthApp; signedIn?: boolean; onClose: () => void }) {
  const [id, setId] = useState(app.client_id ?? '');
  const [secret, setSecret] = useState('');
  const [busy, go] = useGo(onClose);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Google OAuth app"
      description="For mail Workspace does not cover: each person connects their own Google account."
      className="connect"
      actions={
        <>
          {app.source === 'settings' && (
            <Button variant="quiet" disabled={busy} onClick={() => void go('tools.removeGoogleOAuthApp', {}, 'Not removed')}>
              Remove
            </Button>
          )}
          <Foot
            onClose={onClose}
            label="Save"
            busy={busy}
            ready={!!id.trim() && !!secret.trim()}
            onGo={() =>
              void go('tools.setGoogleOAuthApp', { client_id: id.trim(), client_secret: secret.trim() }, 'Not saved').then(
                (ok) => ok && toast({ text: signedIn ? 'Google OAuth app saved' : 'Google OAuth app saved. Connect Google to sign in.', kind: 'done' }),
              )
            }
          />
        </>
      }
    >
      <ol className="connect-guide" aria-label="Setup steps">
        <li>
          Open{' '}
          <a href="https://console.cloud.google.com/apis/library" target="_blank" rel="noreferrer">
            Google Cloud
          </a>{' '}
          and enable <strong>Gmail API</strong>, <strong>Gmail MCP API</strong>, <strong>Google Calendar API</strong>, and{' '}
          <strong>Calendar MCP API</strong>.
        </li>
        <li>
          Under{' '}
          <a href="https://console.cloud.google.com/auth/audience" target="_blank" rel="noreferrer">
            Audience
          </a>
          , set it to <strong>Internal</strong> or <strong>External</strong> with yourself as a test user.
        </li>
        <li>
          Under{' '}
          <a href="https://console.cloud.google.com/auth/clients" target="_blank" rel="noreferrer">
            Clients
          </a>{' '}
          create a <strong>Web application</strong>, check{' '}
          <strong>&ldquo;Use this client for an AI-powered agent&rdquo;</strong>, add the redirect address below, then
          paste the client ID and secret here.
        </li>
      </ol>
      <Copyable label="Redirect address" value={app.redirect_uri} shown />
      <Field label="Client ID" value={id} onValueChange={setId} autoFocus />
      <Field label="Client secret" type="password" value={secret} onValueChange={setSecret} autoComplete="off" />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- Email: what agents may send */

export const MODES = [
  ['ask_first', 'Ask first'],
  ['on_their_own', 'On their own'],
  ['never', 'Never'],
] as const;
const WHAT = [
  ['replies_only', 'Replies only'],
  ['replies_and_new', 'Replies and new'],
] as const;
const TO = [
  ['anyone', 'Anyone'],
  ['known_addresses', 'Known addresses'],
  ['internal', 'Inside the company'],
] as const;
const UNDO = [
  ['0', 'None'],
  ['30', '30 seconds'],
  ['120', '2 minutes'],
  ['600', '10 minutes'],
] as const;
const ASK = [
  ['ask_new_address', 'A new address', 'Ask before writing to a new address'],
  ['ask_legal_money', 'Legal or money', 'Ask on legal or money matters'],
  ['ask_attachments', 'Attachments', 'Ask before sending attachments'],
  ['ask_many_recipients', 'Many recipients', 'Ask before more than 10 recipients'],
  ['ask_outside_cc', 'Outside Cc', 'Ask before copying outside people'],
] as const;
type Ask = (typeof ASK)[number][0];

const n = (v: number | undefined) => (v ?? 0).toLocaleString('en-US');

/** What agents may send: the company's rules (an admin edits them), and each agent's own mode when given the agents. */
export function useSending(agents: { id: string; name: string }[] = []) {
  const admin = useAdmin();
  const q = useQuery({ ...sendingQuery, enabled: admin });
  const [editing, setEditing] = useState(false);
  const e = q.data?.effective;
  if (!e) return { facts: null, actions: null };
  const asks = ASK.filter(([k]) => e[k]).map(([, label]) => label);
  const facts = (
    <>
      <Facts>
        <LabelValue label="Agents send">{wordOf(MODES, e.mode) || 'Ask first'}</LabelValue>
        <LabelValue label="What">{wordOf(WHAT, e.what)}</LabelValue>
        <LabelValue label="To">{wordOf(TO, e.to)}</LabelValue>
        <LabelValue label="A day">{`${n(e.daily_cap)} an agent, ${n(e.mailbox_daily_cap)} a mailbox, ${n(e.company_daily_cap)} in all`}</LabelValue>
        <LabelValue label="Undo">{wordOf(UNDO, String(e.undo_seconds ?? 0))}</LabelValue>
        <LabelValue label="Always ask">{asks.join(', ') || 'Nothing'}</LabelValue>
        {!!e.blocked_recipients?.length && <LabelValue label="Never send to">{e.blocked_recipients.join(', ')}</LabelValue>}
      </Facts>
      {admin && agents.map((a) => <AgentSending key={a.id} bot={a.id} name={a.name} />)}
    </>
  );
  const actions = admin && (
    <>
      <IconButton icon="edit" label="Edit sending" size="sm" onClick={() => setEditing(true)} />
      {editing && <SendingDialog was={e} onClose={() => setEditing(false)} />}
    </>
  );
  return { facts, actions };
}

const AGENT_MODES = [{ value: '', label: 'Company rule' }, ...words(MODES)];

function AgentSending({ bot, name }: { bot: string; name: string }) {
  const q = useQuery(agentSendingQuery(bot));
  return (
    <WhoRow
      actor={`bot:${bot}`}
      name={name}
      right={
        <Select
          label={`${name} sends`}
          labelHidden
          look="quiet"
          options={AGENT_MODES}
          value={q.data ? (q.data.mode ?? '') : null}
          onValueChange={(v) => void press('tools.setAgentSending', { bot, mode: v || null }, 'Not saved')}
        />
      }
    />
  );
}

const num = (v: string) => (v.trim() === '' ? undefined : Math.max(0, Math.round(Number(v))));

function SendingDialog({ was, onClose }: { was: SendPolicy; onClose: () => void }) {
  const [mode, setMode] = useState<string>(was.mode ?? 'ask_first');
  const [what, setWhat] = useState<string>(was.what ?? 'replies_only');
  const [to, setTo] = useState<string>(was.to ?? 'anyone');
  const [agent, setAgent] = useState(String(was.daily_cap ?? ''));
  const [box, setBox] = useState(String(was.mailbox_daily_cap ?? ''));
  const [all, setAll] = useState(String(was.company_daily_cap ?? ''));
  const [outside, setOutside] = useState(String(was.max_outside_recipients ?? 10));
  const [undo, setUndo] = useState(String(was.undo_seconds ?? 0));
  const [asks, setAsks] = useState<Record<Ask, boolean>>(Object.fromEntries(ASK.map(([k]) => [k, !!was[k]])) as Record<Ask, boolean>);
  const [blocked, setBlocked] = useState((was.blocked_recipients ?? []).join(', '));
  const [busy, go] = useGo(onClose);
  const list = blocked.split(/[\s,;]+/).filter(Boolean);
  const change: Record<string, unknown> = {};
  const put = (k: string, v: unknown, old: unknown) => {
    if (v !== undefined && v !== old) change[k] = v;
  };
  put('mode', mode, was.mode);
  put('what', what, was.what);
  put('to', to, was.to);
  put('daily_cap', num(agent), was.daily_cap);
  put('mailbox_daily_cap', num(box), was.mailbox_daily_cap);
  put('company_daily_cap', num(all), was.company_daily_cap);
  put('max_outside_recipients', num(outside), was.max_outside_recipients);
  put('undo_seconds', Number(undo), was.undo_seconds ?? 0);
  for (const [k] of ASK) put(k, asks[k], !!was[k]);
  if (list.join(',') !== (was.blocked_recipients ?? []).join(',')) change.blocked_recipients = list;
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Sending"
      actions={<Foot onClose={onClose} label="Save" busy={busy} ready={Object.keys(change).length > 0} onGo={() => void go('tools.setSending', change, 'Not saved')} />}
    >
      <Select label="Agents send" options={words(MODES)} value={mode} onValueChange={setMode} />
      <Select label="What" options={words(WHAT)} value={what} onValueChange={setWhat} />
      <Select label="To" options={words(TO)} value={to} onValueChange={setTo} />
      <Field label="Per agent per day" type="number" value={agent} onValueChange={setAgent} />
      <Field label="Per mailbox per day" type="number" value={box} onValueChange={setBox} />
      <Field label="Per company per day" type="number" value={all} onValueChange={setAll} />
      <Field label="Outside recipients per email" type="number" value={outside} onValueChange={setOutside} />
      <Select label="Undo" options={words(UNDO)} value={undo} onValueChange={setUndo} />
      {ASK.map(([k, , label]) => (
        <Checkbox key={k} label={label} checked={asks[k]} onCheckedChange={(on) => setAsks({ ...asks, [k]: on })} />
      ))}
      <Field label="Never send to" value={blocked} onValueChange={setBlocked} placeholder="Addresses or domains" />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- a Tico address: the company's shared Inbox */

/** Joins the company's shared Inbox with a code from the customer portal: first who it is, then the person's word. */
export function SharedInboxDialog({ onClose }: { onClose: () => void }) {
  const [code, setCode] = useState('');
  const [seen, setSeen] = useState<SharedInbox | null>(null);
  const [agree, setAgree] = useState(false);
  const [busy, setBusy] = useState(false);
  const [, go] = useGo(onClose);
  const look = async () => {
    setBusy(true);
    try {
      setSeen(await sharedInbox('preview', code.trim()));
    } catch {
      toast({ text: 'That code did not work', kind: 'failed' });
    }
    setBusy(false);
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Join shared Inbox"
      actions={
        seen ? (
          <Foot onClose={onClose} label="Join" busy={busy} ready={agree} onGo={() => void go('tools.joinSharedInbox', { code: code.trim() }, 'Not joined')} />
        ) : (
          <Foot onClose={onClose} label="Next" busy={busy} ready={code.trim().length === 43} onGo={() => void look()} />
        )
      }
    >
      <Field
        label="Connection code"
        type="password"
        value={code}
        onValueChange={(v) => {
          setCode(v);
          setSeen(null);
          setAgree(false);
        }}
        autoFocus
      />
      {seen && (
        <>
          <Facts>
            <LabelValue label="Company">{seen.company.name ?? seen.company.company_id}</LabelValue>
          </Facts>
          <Checkbox label="Share Inbox both ways with this company" checked={agree} onCheckedChange={setAgree} />
        </>
      )}
    </Dialog>
  );
}

/* ---------------------------------------------------------------- phone numbers: requests and quotes */

const LIVE = ['requested', 'quoted', 'accepted', 'approved'];
export const usd = (micros: number) => `$${(micros / 1_000_000).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function requestWord(r: NumberRequest, now: number): { text: string; quote: number | null } {
  if (r.state === 'quoted') {
    const fresh = !!r.price_micros && Number(r.quoted_until ?? 0) > now / 1000;
    return fresh ? { text: `${usd(r.price_micros as number)} for 30 days`, quote: r.price_micros as number } : { text: 'Quote expired', quote: null };
  }
  if (r.state === 'requested') return { text: 'Awaiting quote', quote: null };
  return { text: r.state.charAt(0).toUpperCase() + r.state.slice(1), quote: null };
}

/** The numbers asked for and not yet in use: accept a quote (paid) or cancel. `always`: "No requests" when none. */
export function NumberRequests({ always = false }: { always?: boolean }) {
  const q = useQuery(numberRequestsQuery);
  const [now] = useState(() => Date.now());
  if (faultHides(q)) return <ReadFault name="Requests" reads={[q]} />;
  const live = (q.data ?? []).filter((r) => LIVE.includes(r.state));
  if (!live.length) return always && q.data ? <Empty title="No requests" /> : null;
  return live.map((r) => {
    const w = requestWord(r, now);
    return (
      <div key={r.request_id} className="row urow" title={r.name} data-target={`number-request:${r.request_id}`}>
        <span className="row-title">{r.name}</span>
        <span className="row-ctx">{w.text}</span>
        {w.quote !== null && <Button onClick={() => press('tools.acceptQuote', { request: r.request_id, price_micros: w.quote }, 'Not accepted')}>Accept</Button>}
        <IconButton icon="close" label="Cancel request" size="sm" onClick={() => press('tools.cancelNumberRequest', { request: r.request_id }, 'Not canceled')} />
      </div>
    );
  });
}

/* ---------------------------------------------------------------- the mailing address: its addresses and letters' rules */

export const ADDRESS_STATE: Record<string, string> = { pending_1583: 'Waiting for Form 1583', active: 'Connected', closed: 'Closed' };
export const KINDS: Record<string, string> = { shared: 'Shared', private: 'Private' };
/** What a Read grant on an address names: its Gateway assignment, or an older active address by its exact text. */
export const scopeOf = (a: { assignment_id?: string | null; id?: string | null; address?: string | null; status: string }) =>
  String(a.assignment_id || a.id || '') || (a.status === 'active' && a.address) || '';

/** Every address and open order, each a link to its own page (`address:<id>`). A failed read (the Gateway off) says so. */
export function PostalAddresses() {
  const q = useQuery({ ...postalAddressesQuery, retry: false });
  if (faultHides(q)) return <ReadFault name="Addresses" reads={[q]} />;
  const rows = [
    ...(q.data?.addresses ?? []).map((a) => ({
      id: String(a.assignment_id || a.id || a.address || `${a.state}-${a.kind}`),
      open: scopeOf(a),
      title: a.status === 'active' && a.address ? a.address : `${a.state}, ${KINDS[a.kind] ?? a.kind}`,
      word: ADDRESS_STATE[a.status] ?? a.status,
    })),
    ...(q.data?.orders ?? [])
      .filter((o) => o.status === 'open')
      .map((o) => ({ id: `order:${o.order_id ?? `${o.state}-${o.kind}`}`, open: o.order_id ? `order-${o.order_id}` : '', title: `${o.state}, ${KINDS[o.kind] ?? o.kind}`, word: 'Ordered' })),
  ];
  return rows.map((r) => (
    <Row key={r.id} className="urow" title={r.title} href={r.open ? toolHref(`address:${r.open}`) : undefined} target={`tool:address:${r.open || r.id}`}>
      <span className="row-title">{r.title}</span>
      <span className="row-ctx">{r.word}</span>
    </Row>
  ));
}

const lettersState = (l: { mode: string; availability: string; return_address: unknown }) =>
  l.mode === 'never' ? 'Never' : l.availability === 'unconfigured' ? 'Coming soon' : l.availability !== 'ready' ? 'Not set up' : !l.return_address ? 'Return address needed' : 'Ready';

export interface Postal {
  name?: string;
  line1?: string;
  line2?: string;
  city?: string;
  state?: string;
  postal_code?: string;
}
export const addressLine = (a: Postal | null) => (a ? [a.name, a.line1, a.line2, [a.city, a.state, a.postal_code].filter(Boolean).join(' ')].filter(Boolean).join(', ') : '');

/** What the mailing address can do: send letters (each is paid; a month's cap, a return address), take in emailed
    scans, and where legal letters go. Its ⋯ edits them and checks the sending service. */
export function useLetters() {
  const settings = useQuery(lettersSettingsQuery);
  const intake = useQuery(intakeQuery);
  const legal = useQuery(legalMailQuery);
  const actors = useIdentities()?.actors ?? [];
  const admin = useAdmin();
  const [editing, setEditing] = useState<'out' | 'intake' | null>(null);
  const hideSettings = faultHides(settings);
  const hideIntake = faultHides(intake);
  const hideLegal = faultHides(legal);
  const l = hideSettings ? undefined : settings.data;
  const i = hideIntake ? undefined : intake.data;
  const short = (actor: string) => actor.slice(actor.indexOf(':') + 1);
  const agents = actors.filter((a) => a.kind === 'agent');
  const legalOptions = [{ value: '', label: 'Owner' }, ...agents.map((a) => ({ value: short(a.id), label: a.name }))];
  const facts = (
    <>
      {hideSettings && <ReadFault name="Sending letters" reads={[settings]} />}
      {hideIntake && <ReadFault name="Emailed letters" reads={[intake]} />}
      {hideLegal && <ReadFault name="Legal letters" reads={[legal]} />}
      <Facts>
        {l && <LabelValue label="Sending letters">{lettersState(l)}</LabelValue>}
        {l && <LabelValue label="Agents send">{wordOf(MODES, l.mode)}</LabelValue>}
        {l && <LabelValue label="A month">{l.monthly_cap_micros == null ? 'No cap' : usd(l.monthly_cap_micros)}</LabelValue>}
        {l && <LabelValue label="Return address">{addressLine(l.return_address as Postal | null) || 'None'}</LabelValue>}
        {i && <LabelValue label="Emailed letters">{i.hidden ? 'One you cannot read' : i.inbox_id ? (i.address ?? i.inbox_id) : 'None'}</LabelValue>}
        {i?.inbox_id && !!i.senders?.length && <LabelValue label="From">{i.senders.join(', ')}</LabelValue>}
        {!hideLegal && legal.data !== undefined && (
          <LabelValue label="Legal letters">
            {admin ? (
              <Select
                label="Legal letters go to"
                labelHidden
                look="quiet"
                options={legalOptions}
                value={legal.data ?? ''}
                onValueChange={(v) => void press('tools.setLegalMail', { bot: v || null }, 'Not saved')}
              />
            ) : (
              (actors.find((a) => a.kind === 'agent' && short(a.id) === legal.data)?.name ?? (legal.data || 'Owner'))
            )}
          </LabelValue>
        )}
      </Facts>
    </>
  );
  const actions = admin && (
    <>
      <Menu trigger={<IconButton icon="more" label="Letter settings" size="sm" />}>
        {l && <MenuItem label="Edit sending" onSelect={() => setEditing('out')} />}
        {i && <MenuItem label="Edit emailed letters" onSelect={() => setEditing('intake')} />}
        <MenuItem label="Check" onSelect={() => void press('tools.checkLetters', {}, 'Not checked')} />
      </Menu>
      {editing === 'out' && l && <LettersOutDialog mode={l.mode} cap={l.monthly_cap_micros} address={l.return_address as Postal | null} onClose={() => setEditing(null)} />}
      {editing === 'intake' && i && <IntakeDialog was={i} onClose={() => setEditing(null)} />}
    </>
  );
  return { facts, actions };
}

/** Who may read every letter (an admin's list): its rows and its "+". */
export function useLetterReaders() {
  const admin = useAdmin();
  const grants = useQuery({ ...letterGrantsQuery, enabled: admin });
  const actors = useIdentities()?.actors ?? [];
  if (admin && faultHides(grants)) return { who: <ReadFault name="Letter readers" reads={[grants]} />, add: null };
  if (!admin || !grants.data) return { who: undefined, add: null };
  const short = (actor: string) => actor.slice(actor.indexOf(':') + 1);
  const subject = (type: string, who: string) => `${type === 'bot' ? 'bot' : 'human'}:${who}`;
  const granted = new Set(grants.data.map((g) => subject(g.grantee_type, g.grantee_id)));
  const who = grants.data.map((g) => {
    const actor = subject(g.grantee_type, g.grantee_id);
    const name = actors.find((a) => a.id === actor)?.name ?? g.grantee_id;
    return <WhoRow key={g.id} actor={actor} name={name} onRemove={() => void press('tools.setLetterAccess', { type: g.grantee_type, who: g.grantee_id, read: false }, 'Not removed')} />;
  });
  const add = (
    <AddSomeone
      choices={actors.filter((a) => !granted.has(a.id))}
      onPick={(id) => void press('tools.setLetterAccess', { type: id.startsWith('bot:') ? 'bot' : 'person', who: short(id), read: true }, 'Not added')}
    />
  );
  return { who, add };
}

const ADDRESS_FIELDS: [keyof Postal, string][] = [
  ['name', 'Name'],
  ['line1', 'Street'],
  ['line2', 'Suite'],
  ['city', 'City'],
  ['state', 'State'],
  ['postal_code', 'ZIP'],
];

function LettersOutDialog({ mode: wasMode, cap: wasCap, address: was, onClose }: { mode: string; cap: number | null; address: Postal | null; onClose: () => void }) {
  const [mode, setMode] = useState(wasMode);
  const [cap, setCap] = useState(wasCap == null ? '' : String(wasCap / 1_000_000));
  const [address, setAddress] = useState<Postal>(was ?? {});
  const [busy, go] = useGo(onClose);
  const capMicros = cap.trim() === '' ? null : Math.round(Number(cap) * 1_000_000);
  const filled = ADDRESS_FIELDS.some(([k]) => address[k]?.trim());
  const whole = ['name', 'line1', 'city', 'state', 'postal_code'].every((k) => address[k as keyof Postal]?.trim());
  const ready = (capMicros === null || (Number.isFinite(capMicros) && capMicros >= 0)) && (!filled || whole);
  const trimmed = Object.fromEntries(ADDRESS_FIELDS.map(([k]) => [k, address[k]?.trim() ?? '']).filter(([k, v]) => v || k !== 'line2'));
  const input = { mode, monthly_cap_micros: capMicros, return_address: filled ? { ...trimmed, state: String(trimmed.state).toUpperCase() } : null };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Sending letters"
      actions={<Foot onClose={onClose} label="Save" busy={busy} ready={ready} onGo={() => void go('tools.setLettersOut', input, 'Not saved')} />}
    >
      <Select label="Agents send" options={words(MODES)} value={mode} onValueChange={setMode} />
      <Field label="A month ($)" type="number" value={cap} onValueChange={setCap} placeholder="No cap" />
      {ADDRESS_FIELDS.map(([k, label]) => (
        <Field key={k} label={label} value={address[k] ?? ''} onValueChange={(v) => setAddress({ ...address, [k]: v })} />
      ))}
    </Dialog>
  );
}

function IntakeDialog({ was, onClose }: { was: { inbox_id?: string | null; senders?: string[] | null }; onClose: () => void }) {
  const boxes = useQuery(inboxesQuery);
  const [inbox, setInbox] = useState(was.inbox_id ?? '');
  const [senders, setSenders] = useState((was.senders ?? []).join(', '));
  const [busy, go] = useGo(onClose);
  const list = [...new Set(senders.toLowerCase().split(/[\s,;]+/).filter(Boolean))];
  const options = [
    { value: '', label: 'None' },
    ...(boxes.data ?? []).filter((b) => b.kind === 'email').map((b) => ({ value: b.inbox_id, label: b.name ? `${b.name}, ${b.address}` : b.address })),
  ];
  if (was.inbox_id && !options.some((o) => o.value === was.inbox_id)) options.push({ value: was.inbox_id, label: was.inbox_id });
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Emailed letters"
      actions={
        <Foot onClose={onClose} label="Save" busy={busy} ready={!inbox || list.length > 0} onGo={() => void go('tools.setIntake', { inbox: inbox || null, senders: inbox ? list : [] }, 'Not saved')} />
      }
    >
      <Select label="Inbox" options={options} value={inbox} onValueChange={setInbox} />
      {inbox && <Field label="Senders" value={senders} onValueChange={setSenders} placeholder="scans@provider.com, @provider.com" />}
    </Dialog>
  );
}

