import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { CompanyLink, useCompanyLink } from './CompanyLink';
import { companyLinkQuery } from './serverLink';

/* Settings › General › Tico company: optional, quiet when there is no link, and linked only to the company previewed. */

const CODE = 'a'.repeat(43);
const ACME = { id: 'c1', name: 'Acme', slug: 'acme' };
const LINKED = { company: ACME, credit: { balance_cents: 1250 }, portal_url: 'https://app.tico.dev/acme' };
type Answer = { status?: number; body: unknown };
let sent: { method: string; body: unknown }[] = [];
let reads = 0;

function serve(reply: (method: string, body: { preview?: boolean } | undefined) => Answer | Promise<Answer>) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (!String(url).includes('/company/server-connection')) return Response.json({});
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as { preview?: boolean }) : undefined;
    if (method === 'GET') reads++;
    else sent.push({ method, body });
    const { status = 200, body: answer } = await reply(method, body);
    return Response.json(answer, { status });
  });
}
function AdminLink() {
  return <CompanyLink link={useCompanyLink(true)} />;
}
const show = () =>
  render(
    <QueryClientProvider client={queryClient}>
      <AdminLink />
    </QueryClientProvider>,
  );
const type = (value: string) => fireEvent.change(screen.getByLabelText('Server code'), { target: { value } });

beforeEach(() => {
  sent = [];
  reads = 0;
  queryClient.clear();
  queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: '' });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('Settings › General › Tico company', () => {
  it('unlinked, shows the form with no warning, and connects only after the preview names the company', async () => {
    serve((method, body) => ({ body: method === 'GET' ? { company: null } : body?.preview ? { company: ACME, preview: true } : LINKED }));
    show();
    const section = await screen.findByRole('region', { name: 'Tico company' });
    expect(within(section).queryByRole('alert')).toBeNull();
    expect(within(section).queryByRole('button', { name: 'Connect' })).toBeNull();
    type(CODE);
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));
    expect(await screen.findByText('$12.50')).toBeTruthy();
    expect(sent.map((s) => s.body)).toEqual([{ code: CODE, preview: true }, { code: CODE, preview: false }]);
  });

  it('a code changed while its preview is out never offers Connect for the earlier company', async () => {
    let answer!: (a: Answer) => void;
    serve((method) => (method === 'GET' ? { body: { company: null } } : new Promise<Answer>((r) => (answer = r))));
    show();
    await screen.findByLabelText('Server code');
    type(CODE);
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    type('b'.repeat(43));
    answer({ body: { company: ACME, preview: true } });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Preview' }).hasAttribute('disabled')).toBe(false));
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull();
  });

  it('says why a code was refused beside the form', async () => {
    const detail = 'That server code was already used. Make a new one on app.tico.dev.';
    serve((method) => (method === 'GET' ? { body: { company: null } } : { status: 409, body: { error: { code: 'code_used', detail } } }));
    show();
    await screen.findByLabelText('Server code');
    // where a new code is made is one press away
    expect(screen.getByRole('link', { name: 'app.tico.dev' }).getAttribute('href')).toBe('https://app.tico.dev');
    type(CODE);
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    expect((await screen.findByRole('alert')).textContent).toMatch(/already used/);
  });

  it('linked, disconnects only once confirmed, back to the form', async () => {
    serve((method) => ({ body: method === 'DELETE' ? { company: null } : LINKED }));
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    expect(sent).toEqual([]);
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disconnect' }));
    expect(await screen.findByLabelText('Server code')).toBeTruthy();
    expect(sent.map((s) => s.method)).toEqual(['DELETE']);
  });

  it('linked with no balance yet, says so and never $0.00', async () => {
    serve(() => ({ body: { ...LINKED, credit: { balance_cents: null } } }));
    show();
    expect(await screen.findByText('No credit yet')).toBeTruthy();
    expect(screen.queryByText('$0.00')).toBeNull();
  });

  it.each([
    [false, 'No card', 'Add card'],
    [true, 'Card on file', 'Manage billing'],
  ])('linked with a card on file: %s, says so and opens its billing page', async (has_payment_method, words, link) => {
    serve(() => ({ body: { ...LINKED, has_payment_method, billing_url: 'https://app.tico.dev/billing' } }));
    show();
    expect(await screen.findByText(words)).toBeTruthy();
    expect(screen.getByRole('link', { name: link }).getAttribute('href')).toBe('https://app.tico.dev/billing');
  });

  it.each(['javascript:alert(1)', 'http://app.tico.dev/billing', 'https://ana@app.tico.dev/', 'billing', null])(
    'never links a billing or portal address of %s',
    async (url) => {
      serve(() => ({ body: { ...LINKED, has_payment_method: false, billing_url: url, portal_url: url } }));
      show();
      await screen.findByText('No card');
      expect(screen.queryByRole('link')).toBeNull();
    },
  );

  it('says nothing of a card before Tico Cloud has', async () => {
    serve(() => ({ body: { ...LINKED, has_payment_method: null, cloud_burst_eligible: null, billing_url: null } }));
    show();
    await screen.findByText('$12.50');
    expect(screen.queryByText('Payment method')).toBeNull();
  });

  it('a disconnect in flight keeps its dialog; refused, it closes and the company stays linked', async () => {
    let answer!: (a: Answer) => void;
    serve((method) => (method === 'GET' ? { body: LINKED } : new Promise<Answer>((r) => (answer = r))));
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel' }).hasAttribute('disabled')).toBe(true);
    answer({ status: 409, body: { error: { code: 'company_connection_unavailable', detail: 'Not now.' } } });
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(screen.getByText('$12.50')).toBeTruthy();
  });

  it.each([{ hosted: 'invited' }, { demo: true }, { rehearsal: true }])('neither asks for nor draws a link, even a held one, on %o', async (kind) => {
    queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: '', ...kind });
    queryClient.setQueryData(companyLinkQuery.queryKey, LINKED);
    await queryClient.invalidateQueries({ queryKey: companyLinkQuery.queryKey });
    serve(() => ({ body: LINKED }));
    const { container } = show();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(container.textContent).toBe('');
    expect(reads).toBe(0);
  });

  it('draws nothing for a person the server refuses', async () => {
    serve(() => ({ status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } }));
    const { container } = show();
    await waitFor(() => expect(queryClient.getQueryState(companyLinkQuery.queryKey)?.status).toBe('error'));
    expect(container.textContent).toBe('');
    expect(reads).toBe(1);
  });
});
