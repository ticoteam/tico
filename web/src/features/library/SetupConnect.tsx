import { useQuery } from '@tanstack/react-query';
import { useState, type FormEvent, type ReactNode } from 'react';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { newId } from '@/lib/ids';
import { press } from './parts';
import { addApiTool, addMcp, catalogQuery, googleQuery, myGoogleQuery, probeMcp, startSignIn, toolsQuery, type CatalogService, type ToolRow } from './queries';
import { OAuthAppDialog } from './ToolSettings';

/* The first run's connect buttons (SetupChat, in Tico's sheet), each with the card's Skip beside it: the person's own
   Google, and a tool a setup file named. A key is added in place; a sign-in leaves for the provider's page and comes
   back to the app, where setup is still open. */

/** Connect Google with the install's OAuth app, or set that app up first (an admin's, as Tools › Settings › Email). */
export function ConnectGoogle({ skip }: { skip: ReactNode }) {
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const [setting, setSetting] = useState(false);
  const app = google.data?.can_admin ? google.data.oauth : undefined;
  const connect = mine.data?.configured
    ? () => press('tools.connectMyGoogle', {}, 'Not connected')
    : app && app.source !== 'env'
      ? () => setSetting(true)
      : null;
  return (
    <div className="setup-acts">
      {connect && (
        <Button variant="primary" onClick={connect}>
          Connect Google
        </Button>
      )}
      {skip}
      {setting && app && <OAuthAppDialog app={app} onClose={() => setSetting(false)} />}
    </div>
  );
}

/** A named tool's way in: its vendor's MCP sign-in, else a key for a catalog service, else Tools. Slack is not a tool
    this install connects. */
export function ConnectTool({ id, name, skip }: { id: string; name: string; skip: ReactNode }) {
  const catalog = useQuery(catalogQuery);
  const index = useQuery(toolsQuery);
  const [pasting, setPasting] = useState(false);
  const service = catalog.data?.find((s) => s.id === id);
  if (pasting && service) return <KeyForm service={service} onCancel={() => setPasting(false)} />;
  const connect =
    id === 'slack' || !catalog.data ? null : !service ? (
      <Button variant="primary" onClick={() => press('tools.open', {}, 'Not opened')}>
        Open Tools
      </Button>
    ) : (
      <Button
        variant="primary"
        onClick={
          service.mcp_url
            ? async () => {
                if (!(await signIn(service, index.data?.rows ?? []))) setPasting(true);
              }
            : () => setPasting(true)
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
    page. False when the server has no sign-in of its own to start: the card takes a key instead. */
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
function KeyForm({ service, onCancel }: { service: CatalogService; onCancel: () => void }) {
  const [value, setValue] = useState('');
  const [attempt, setAttempt] = useState(newId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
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
