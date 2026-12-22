import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { CompanyLink } from './CompanyLink';

/* Settings › General › Tico company: optional, quiet when there is no link, and linked only to the company previewed. */

const CODE = 'a'.repeat(43);
const ACME = { id: 'c1', name: 'Acme', slug: 'acme' };
const LINKED = { company: ACME, credit: { balance_cents: 1250 }, portal_url: 'https://app.tico.dev/acme' };
type Answer = { status?: number; body: unknown };
let sent: { method: string; body: unknown }[] = [];

function serve(reply: (method: string, body: { preview?: boolean } | undefined) => Answer | Promise<Answer>) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (!String(url).includes('/company/server-connection')) return Response.json({});
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as { preview?: boolean }) : undefined;
    if (method !== 'GET') sent.push({ method, body });
    const { status = 200, body: answer } = await reply(method, body);
    return Response.json(answer, { status });
  });
}
const show = () =>
  render(
    <QueryClientProvider client={queryClient}>
      <CompanyLink />
    </QueryClientProvider>,
  );
const type = (value: string) => fireEvent.change(screen.getByLabelText('Server code'), { target: { value } });

beforeEach(() => {
  sent = [];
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

  it('is not drawn where there is nothing to link: a server Tico hosts, or a person the server refuses', async () => {
    queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: 'invited' });
    serve(() => ({ body: { company: null } }));
    const { container } = show();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(container.textContent).toBe('');
    cleanup();
    queryClient.clear();
    serve(() => ({ status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } }));
    const refused = show();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(refused.container.textContent).toBe('');
  });
});
