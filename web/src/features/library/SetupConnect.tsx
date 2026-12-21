import { useQuery } from '@tanstack/react-query';
import { useState, type FormEvent, type ReactNode } from 'react';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { newId } from '@/lib/ids';
import { press } from './parts';
import { addApiTool, addMcp, catalogQuery, googleQuery, myGoogleQuery, probeMcp, startSignIn, toolsQuery, type CatalogService, type ToolRow } from './queries';
import { OAuthAppDialog, SetupDialog } from './ToolSettings';

/* The first run's connect buttons (SetupChat, in Tico's sheet), each with the card's Skip beside it: the person's own
   Google, and a tool a setup file named. A key is added in place; a sign-in leaves for the provider's page and comes
   back to the app, where setup is still open. */

/** Connect Google with the install's OAuth app. Without one there is nothing to sign in to yet, and making one takes a
    Google Cloud project, so Skip leads and an admin may set the app up (as Tools › Settings › Email). */
export function ConnectGoogle({ onSkip }: { onSkip: () => void }) {
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const [setting, setSetting] = useState(false);
  const app = google.data?.can_admin ? google.data.oauth : undefined;
  const configured = !!mine.data?.configured;
  const missing = !configured && !mine.isPending;
  // a sign-in that came back refused says why here, as Tools › Settings › Email does
  const failed = mine.data?.status === 'failed';
  return (
    <>
      {failed && (
        <span className="f-err" role="status">
          {mine.data?.message || 'Not connected'}
        </span>
      )}
      {missing && <span className="setup-hint">Optional — you can connect Gmail later in Library › Tools.</span>}
      <div className="setup-acts">
        {configured && (
          <Button variant="primary" onClick={() => press('tools.connectMyGoogle', {}, 'Not connected')}>
            {failed ? 'Try again' : 'Connect Google'}
          </Button>
        )}
        {missing && app && app.source !== 'env' && (
          <Button variant="quiet" onClick={() => setSetting(true)}>
            Set up Google OAuth
          </Button>
        )}
        <Button variant={missing ? 'primary' : undefined} onClick={onSkip}>
          Skip
        </Button>
        {setting && app && <OAuthAppDialog app={app} onClose={() => setSetting(false)} />}
      </div>
    </>
  );
}

/** The Connect card a message shows its reader in a chat (`refs.shows`, `connect:google`, backend/connect_cards.py):
    their own Google state, read live as Tools › Settings › Email reads it, with only the buttons that work for them, in
    place. Connected (their own sign-in, or Workspace covers their mailbox), it says so and asks nothing. */
export function InlineGoogleConnect() {
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const [dialog, setDialog] = useState<'oauth' | 'setup' | null>(null);
  const g = google.data;
  if (!g) return null;
  const me = mine.data;
  if (me?.status === 'connected' || g.me?.covered_by_workspace)
    return (
      <div className="kcard" data-target="connect:google">
        <div className="kh">
          <Icon name="check" />
          <span className="grow">Email & Calendar connected</span>
        </div>
      </div>
    );
  const failed = me?.status === 'failed';
  // the Workspace key Google has not allowed yet: a first key (`workspace` while none is active), or a replacement
  const waiting = g.pending ?? (g.workspace?.status === 'pending' ? g.workspace : null);
  const app = g.can_admin && g.oauth && g.oauth.source !== 'env' ? g.oauth : undefined;
  // their own sign-in's state while it loads is the app's: no Set up flashes before Connect Google
  const own = (me?.configured ?? g.oauth?.configured) ? 'connect' : app ? 'oauth' : null;
  const workspace = !g.can_admin ? null : waiting ? 'Continue setup' : !g.workspace ? 'Connect Workspace' : null;
  const mailbox = g.me?.mailbox ?? me?.mailbox ?? '';
  return (
    <div className="kcard" data-target="connect:google">
      <div className="kh">
        <Icon name="mail" />
        <span className="grow">Email & Calendar</span>
      </div>
      {failed && (
        <span className="f-err" role="status">
          {me?.message || 'Not connected'}
        </span>
      )}
      {!own && !workspace ? (
        <p>
          Ask an admin to set up Google. <Link href="/library/tools?tool=mailbox">Open Email</Link>
        </p>
      ) : (
        <div className="msg-browsers">
          {own === 'connect' && (
            <Button variant="primary" onClick={() => press('tools.connectMyGoogle', {}, 'Not connected')}>
              {failed ? 'Try again' : 'Connect Google'}
            </Button>
          )}
          {own === 'oauth' && (
            <Button variant={workspace ? 'plain' : 'primary'} onClick={() => setDialog('oauth')}>
              Set up
            </Button>
          )}
          {workspace && (
            <Button variant={own === 'connect' ? 'plain' : 'primary'} onClick={() => setDialog('setup')}>
              {workspace}
            </Button>
          )}
        </div>
      )}
      {dialog === 'oauth' && app && <OAuthAppDialog app={app} onClose={() => setDialog(null)} />}
      {dialog === 'setup' && <SetupDialog domain={(waiting ?? g.workspace)?.domain ?? (mailbox.split('@')[1] ?? '').toLowerCase()} onClose={() => setDialog(null)} />}
    </div>
  );
}

/** A named tool's way in: its vendor's MCP sign-in, else a key for a catalog service, else Tools. Slack is not a tool
    this install connects. */
export function ConnectTool({ id, name, skip }: { id: string; name: string; skip: ReactNode }) {
  const catalog = useQuery(catalogQuery);
  const index = useQuery(toolsQuery);
  // a key to paste, with why the sign-in did not start when it failed
  const [pasting, setPasting] = useState<{ why: string | null } | null>(null);
  const service = catalog.data?.find((s) => s.id === id);
  if (pasting && service) return <KeyForm service={service} why={pasting.why} onCancel={() => setPasting(null)} />;
  // Open Tools is a link: on a phone, a link pressed in Tico's card puts the card down to show the page
  const connect =
    id === 'slack' || !catalog.data ? null : !service ? (
      <Link className="btn btn-fill" href="/library/tools">
        Open Tools
      </Link>
    ) : (
      <Button
        variant="primary"
        // the tools read first, so a second press signs the row the first one added in again
        disabled={!!service.mcp_url && index.isPending}
        onClick={
          service.mcp_url
            ? async () => {
                try {
                  if (!(await signIn(service, index.data?.rows ?? []))) setPasting({ why: null });
                } catch (err) {
                  setPasting({ why: err instanceof Error && err.message ? err.message : 'Sign-in did not start' });
                }
              }
            : () => setPasting({ why: null })
        }
      >
        {`Connect ${name}`}
      </Button>
    );
  return (
    <>
      {id === 'slack' && <span className="setup-sub">Slack isn’t on this server yet</span>}
      <div className="setup-acts">
        {connect}
        {skip}
      </div>
    </>
  );
}

/** The vendor's MCP server, added once (a row already there for its address is signed in again), then its sign-in
    page. False when the server has no sign-in of its own to start: the card takes a key instead, as it does when this
    throws (the server down, or a row there that signs in with a key). */
async function signIn(service: CatalogService, rows: readonly ToolRow[]): Promise<boolean> {
  const host = new URL(service.mcp_url).host;
  let tool = rows.find((r) => r.kind === 'api' && r.detail === host)?.id.replace(/^api:/, '');
  if (!tool) {
    const probe = await probeMcp(service.mcp_url);
    if (!probe.oauth || !probe.dcr) return false;
    tool = (await addMcp({ name: service.name, url: service.mcp_url, auth: 'oauth' })).id;
  }
  window.location.assign((await startSignIn(tool)).authorize_url);
  return true;
}

/** A catalog service's key, sent once with the new tool (one request key per key typed, as Find or connect). */
function KeyForm({ service, why, onCancel }: { service: CatalogService; why: string | null; onCancel: () => void }) {
  const [value, setValue] = useState('');
  const [attempt, setAttempt] = useState(newId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(why);
  const save = async (e: FormEvent) => {
    e.preventDefault();
    if (!value.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await addApiTool({ name: service.name, service: service.id, auth_scheme: service.auth_scheme, key: value.trim() }, attempt);
      setValue('');
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : 'Not added');
    }
    setBusy(false);
  };
  return (
    <form className="setup-key" onSubmit={(e) => void save(e)}>
      <Field
        label={`${service.name} key`}
        labelHidden
        placeholder="API key"
        type="password"
        value={value}
        onValueChange={(v) => {
          setValue(v);
          setAttempt(newId());
        }}
        autoComplete="off"
        autoFocus
      />
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="setup-acts">
        <Button variant="quiet" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" busy={busy} disabled={!value.trim()}>
          Connect
        </Button>
      </div>
    </form>
  );
}
