import { useQuery } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { reasonIn, refusalFor } from '@/actions';
import { refused } from '@/actions/run';
import { configQuery, selfHosted } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { toast } from '@/kit/Toast';
import { ReadFault, Section } from '@/pagekinds';
import { companyLinkQuery, connectCompany, disconnectCompany, previewCompany, type CompanyConnection } from './serverLink';
import { Foot, Line, Verb, isForbidden } from './parts';

const money = (cents: number) => (cents / 100).toLocaleString('en-US', { style: 'currency', currency: 'USD' });

/** `url` when it is a plain https page, else undefined: what a linked company sends is opened in the person's browser. */
function httpsPage(url: string | null | undefined): string | undefined {
  try {
    const page = new URL(url ?? '');
    return page.protocol === 'https:' && !page.username && !page.password ? page.href : undefined;
  } catch {
    return undefined;
  }
}

/** The optional link from this server to a company on app.tico.dev, for the owner and the admins. Unlinked is the
    ordinary state of a self-run server: a note and the form, never a warning. A server Tico runs, a demo and a
    rehearsal copy have no link to change, so they neither ask for it nor draw it. */
export function useCompanyLink(admin: boolean) {
  const { data: config } = useQuery(configQuery);
  const own = admin && selfHosted(config);
  const link = useQuery({ ...companyLinkQuery, enabled: own });
  return own ? link : null;
}

export function CompanyLink({ link }: { link: ReturnType<typeof useCompanyLink> }) {
  if (!link) return null;
  const linked = link.data?.company;
  if (link.isError && !link.data) {
    if (isForbidden(link.error)) return null;
    return (
      <Section name="Tico company" target="setting:tico-company">
        <ReadFault what="The Tico company link" reads={[link]} inline />
      </Section>
    );
  }
  if (!link.data) return null;
  return (
    <Section name="Tico company" target="setting:tico-company">
      {linked ? <Linked name={linked.name} view={link.data} /> : <LinkForm />}
    </Section>
  );
}

function Linked({ name, view }: { name: string; view: CompanyConnection }) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const cents = view.credit?.balance_cents;
  const card = view.has_payment_method;
  const billing = httpsPage(view.billing_url);
  const portal = httpsPage(view.portal_url);
  const disconnect = async () => {
    setBusy(true);
    try {
      await disconnectCompany();
    } catch (e) {
      toast(refusalFor(e, 'Not disconnected'));
    } finally {
      setBusy(false);
      setAsking(false);
    }
  };
  return (
    <>
      <Facts label="Tico company">
        <LabelValue label="Company">{name}</LabelValue>
        <LabelValue label="Credit">{typeof cents === 'number' ? money(cents) : 'No credit yet'}</LabelValue>
        {typeof card === 'boolean' && (
          <Line label="Payment method">
            {card ? 'Card on file' : 'No card'}
            {billing && (
              <a className="verb" href={billing} target="_blank" rel="noopener noreferrer">
                {card ? 'Manage billing' : 'Add card'}
              </a>
            )}
          </Line>
        )}
        {view.cloud_burst_eligible === true && <LabelValue label="Cloud Burst">Ready</LabelValue>}
      </Facts>
      <Foot>
        {portal && (
          <a className="verb" href={portal} target="_blank" rel="noopener noreferrer">
            Open app.tico.dev
          </a>
        )}
        <Verb quiet onClick={() => setAsking(true)}>
          Disconnect
        </Verb>
      </Foot>
      <Dialog
        open={asking}
        onOpenChange={(open) => !busy && setAsking(open)}
        alert
        title={`Disconnect from ${name}?`}
        description="Tico keeps running on your own computers. A Tico Gateway key that came with the link stops working; one you pasted stays."
        actions={
          <>
            <Button variant="quiet" disabled={busy} onClick={() => setAsking(false)}>
              Cancel
            </Button>
            <Button variant="primary" busy={busy} onClick={() => disconnect()}>
              Disconnect
            </Button>
          </>
        }
      />
    </>
  );
}

/** The server code, whose company it is, then Connect. The code is held here only and goes when it is used. */
function LinkForm() {
  const [code, setCode] = useState('');
  const [found, setFound] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const typed = useRef('');
  const type = (next: string) => {
    typed.current = next;
    setCode(next);
    setFound(null);
    setError('');
  };
  const go = async (send: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try {
      await send();
    } catch (e) {
      setFound(null);
      setError(reasonIn(refused(e)) ?? 'Not linked. Try again.');
    }
    setBusy(false);
  };
  const sent = code.trim();
  const preview = () =>
    go(async () => {
      const company = await previewCompany(sent);
      // a code changed while the answer was out names another company
      if (typed.current.trim() === sent) setFound(company?.name ?? null);
    });
  return (
    <div className="set-add set-dir">
      <p className="set-cmd-note">
        Optional: link a Tico Cloud company to use Cloud Burst, Tico Gateway or Tico Inbox. Not required to run Tico on your own computers. Get a server code at{' '}
        <a className="verb" href="https://app.tico.dev" target="_blank" rel="noopener noreferrer">
          app.tico.dev
        </a>
        .
      </p>
      <Field label="Server code" type="password" autoComplete="off" value={code} onValueChange={type} />
      {error && (
        <p className="set-cmd-note" role="alert">
          {error}
        </p>
      )}
      {found ? (
        <>
          <p className="set-cmd-note" role="status">
            This code is for <b>{found}</b>.
          </p>
          <Button variant="primary" busy={busy} onClick={() => go(() => connectCompany(sent))}>
            Connect
          </Button>
        </>
      ) : (
        <Button busy={busy} disabled={!sent} onClick={() => preview()}>
          Preview
        </Button>
      )}
    </div>
  );
}
