import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useSearch } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
// eslint-disable-next-line no-restricted-imports -- the test lends its router to dispatch, as the shell's ActionsRoot does
import { bind } from '@/actions/bind';
import { queryClient } from '@/data';
import { ContactsPage, shown } from './ContactsPage';
import { loadContacts } from './routing';
import { attributesQuery, cardQuery, contactsQuery, countsQuery, saveFact, typesQuery, type Card } from './queries';
import { contactsSearch } from './search';

/* Contacts: the list, its tabs and filters, and a contact beside it: facts, notes, rules, links and a place. What a
   person sees and presses, and what is sent. Made-up contacts only. */

// jsdom lays nothing out, so the virtual list would draw no rows: here it draws them all (its own tests cover the rest).
vi.mock('@/kit/VirtualList', () => ({
  VirtualList: <T,>({ items, getKey, renderItem, label }: { items: readonly T[]; getKey: (t: T) => string; renderItem: (t: T, i: number) => ReactNode; label?: string }) => (
    <div role="list" aria-label={label}>
      {items.map((t, i) => (
        <div key={getKey(t)}>{renderItem(t, i)}</div>
      ))}
    </div>
  ),
}));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

interface Sent {
  url: string;
  method: string;
  body: unknown;
}
function serve(reply: (url: string, method: string) => unknown = () => ({})) {
  const sent: Sent[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = reply(String(url), method);
    if (r instanceof Response) return r;
    return new Response(JSON.stringify(r), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}
const writes = (sent: Sent[]) => sent.filter((x) => x.method !== 'GET').map(({ url, method, body }) => ({ url, method, body }));

function at(path: string, node: ReactNode = null) {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: path.split('?')[0] ?? '/', component: () => node });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([page, any]), history: createMemoryHistory({ initialEntries: [path] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const row = (o: Record<string, unknown>) => ({ type: 'person', status: 'active', primary_email: null, primary_domain: null, last_activity_at: null, ...o });
const card = (o: Partial<Card> & Record<string, unknown> = {}): Card => ({
  id: 'c1',
  type: 'person',
  name: 'Ada Sample',
  status: 'active',
  primary_email: null,
  primary_domain: null,
  last_activity_at: null,
  summary: null,
  values: {},
  links: [],
  notes: [],
  ...o,
});
const people = (count = 1) => {
  queryClient.setQueryData(typesQuery.queryKey, [{ key: 'person', name: 'Person', plural_name: 'People' }]);
  queryClient.setQueryData(countsQuery.queryKey, [{ type: 'person', count }]);
};
/** One contact open beside an empty list of its type. */
const seed = (c: Card, attributes: unknown[] = []) => {
  queryClient.setQueryData(typesQuery.queryKey, [{ key: c.type, name: c.type, plural_name: c.type }]);
  queryClient.setQueryData(countsQuery.queryKey, [{ type: c.type, count: 1 }]);
  queryClient.setQueryData(contactsQuery(c.type, '').queryKey, { pages: [{ rows: [], next: null }], pageParams: [''] });
  queryClient.setQueryData(cardQuery(c.id).queryKey, c);
  queryClient.setQueryData(attributesQuery(c.type).queryKey, attributes as never);
};

describe('a fact', () => {
  it('shows as words', () => {
    const v = (value: unknown) => ({ value, source_type: 'hub', source_id: null, updated_at: '' });
    expect(shown(undefined)).toBe('');
    expect(shown(v('a@example.com'))).toBe('a@example.com');
    expect(shown([v('one'), v(null), v(2)])).toBe('one, 2');
  });

  it('shows at once and is put back on a refusal', async () => {
    serve(() => new Response(JSON.stringify({ detail: 'invalid' }), { status: 422, headers: { 'Content-Type': 'application/json' } }));
    queryClient.setQueryData(cardQuery('c1').queryKey, card({ values: { role: { value: 'Buyer', source_type: 'hub', source_id: null, updated_at: '' } } }));
    const done = saveFact('c1', 'person', 'role', 'Seller');
    expect(queryClient.getQueryData<Card>(cardQuery('c1').queryKey)?.values.role).toMatchObject({ value: 'Seller' });
    await expect(done).rejects.toBeTruthy();
    expect(queryClient.getQueryData<Card>(cardQuery('c1').queryKey)?.values.role).toMatchObject({ value: 'Buyer' });
  });

  it('shows past values in the panel from the field’s ⋯ @s835', async () => {
    const sent = serve((url) =>
      url.includes('/entities/history')
        ? { rows: [{ id: 'h1', value: 'Intern', source_type: 'email', source_id: null, confidence: null, active_from: null, active_until: '2026-10-01T00:00:00Z' }], next: null }
        : { detail: 'not_found' },
    );
    seed(card({ values: { role: { value: 'Buyer', source_type: 'hub', source_id: null, updated_at: '' } } }), [{ key: 'role', name: 'Role', value_type: 'text', multiple: false, sensitive: false }]);
    at('/library/contacts?panel=c1', <ContactsPage search={{ panel: 'c1' }} />);
    fireEvent.click(await screen.findByRole('button', { name: 'More on Role' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'History' }));
    expect(await screen.findByText('Intern')).toBeTruthy();
    expect(sent.some((x) => x.url === '/api/v2/entities/history?ref=c1&attribute=role')).toBe(true);
    expect(writes(sent)).toEqual([]);
  });
});

describe('the list', () => {
  it('opens with its tabs’ counts, so no tab moves along as they land', async () => {
    const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
    let count = () => {};
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url).endsWith('/entities/counts')) await new Promise<void>((go) => (count = go));
      return json({ types: [], counts: [], rows: [], next: null });
    });
    let open = false;
    const loaded = loadContacts(queryClient, {}).then(() => (open = true));
    await waitFor(() => expect(queryClient.getQueryData(contactsQuery('person', '').queryKey)).toBeTruthy());
    expect(open).toBe(false);
    count();
    await loaded;
    expect(queryClient.getQueryState(countsQuery.queryKey)?.status).toBe('success');
  });

  it('says so when there are none', async () => {
    serve();
    queryClient.setQueryData(typesQuery.queryKey, []);
    queryClient.setQueryData(countsQuery.queryKey, []);
    queryClient.setQueryData(contactsQuery('person', '').queryKey, { pages: [{ rows: [], next: null }], pageParams: [''] });
    at('/library/contacts', <ContactsPage search={{}} />);
    expect(await screen.findByText('No contacts yet')).toBeTruthy();
  });

  it('shows the plain empty state for an empty tab, and Nothing matches only for a search', async () => {
    serve();
    queryClient.setQueryData(typesQuery.queryKey, [
      { key: 'person', name: 'Person', plural_name: 'People' },
      { key: 'organization', name: 'Organization', plural_name: 'Organizations' },
    ]);
    queryClient.setQueryData(countsQuery.queryKey, [{ type: 'organization', count: 2 }]);
    queryClient.setQueryData(contactsQuery('person', '').queryKey, { pages: [{ rows: [], next: null }], pageParams: [''] });
    at('/library/contacts', <ContactsPage search={{}} />);
    expect(await screen.findByText('No people yet')).toBeTruthy();
    expect(screen.queryByText('Nothing matches')).toBeNull();
    cleanup();
    queryClient.setQueryData(contactsQuery('person', 'zz').queryKey, { pages: [{ rows: [], next: null }], pageParams: [''] });
    at('/library/contacts?q=zz', <ContactsPage search={{ q: 'zz' }} />);
    expect(await screen.findByText('Nothing matches')).toBeTruthy();
  });

  it('Add makes a contact of the tab’s kind by its name and opens it beside the list', async () => {
    const sent = serve((url, method) => (method === 'POST' && url === '/api/v2/entities' ? { id: 'c9', created: true, changed: ['name'] } : { rows: [], next: null }));
    people();
    queryClient.setQueryData(contactsQuery('person', '').queryKey, { pages: [{ rows: [row({ id: 'c1', name: 'Ada Sample' })], next: null }], pageParams: [''] } as never);
    const router = at('/library/contacts', <ContactsPage search={{}} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add person' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Robin Sample' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(writes(sent)).toEqual([{ url: '/api/v2/entities', method: 'POST', body: { type: 'person', match: { name: 'Robin Sample' }, name: 'Robin Sample' } }]));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ panel: 'c9' }));
  });

  it('shows what each contact is to us, each opening beside the list, and filters by relationship @s785', async () => {
    const sent = serve(() => ({ rows: [], next: null }));
    people(2);
    queryClient.setQueryData(contactsQuery('person', '').queryKey, {
      pages: [
        {
          rows: [
            row({ id: 'c1', name: 'Ada Sample', links_to_us: ['customer_of'], sources: ['mailbox', 'meeting'] }),
            // no link of her own: her organization's
            row({ id: 'c2', name: 'Bo Sample', links_to_us: [], organization: { id: 'o1', name: 'Sample Seeds', links_to_us: ['vendor_to'] }, sources: ['finance_book'] }),
          ],
          next: null,
        },
      ],
      pageParams: [''],
    } as never);
    const router = at('/library/contacts', <ContactsPage search={{}} />);
    const ada = (await screen.findByText('Ada Sample')).closest('a') as HTMLElement;
    expect(ada.getAttribute('href')).toBe('/library/contacts?panel=c1');
    expect(within(ada).getByText('Customer')).toBeTruthy();
    const bo = screen.getByText('Bo Sample').closest('a') as HTMLElement;
    expect(within(bo).getByText('Vendor')).toBeTruthy();
    expect(within(bo).getByText('Sample Seeds')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Relationship' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Customer' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ link: 'customer_of' }));
    cleanup();
    at('/library/contacts?link=customer_of', <ContactsPage search={{ link: 'customer_of' }} />);
    expect(await screen.findByRole('button', { name: 'Clear Customer' })).toBeTruthy();
    await waitFor(() => expect(sent.some((x) => x.url.startsWith('/api/v2/entities/find/person?link=customer_of'))).toBe(true));
  });

  it('keeps the relationship filter when opening a row and when searching', async () => {
    serve(() => ({ rows: [], next: null, types: [], counts: [] }));
    queryClient.setQueryData(contactsQuery('person', '', 'customer_of').queryKey, { pages: [{ rows: [row({ id: 'c1', name: 'Ada Sample' })], next: null }], pageParams: [''] } as never);
    const router = at('/library/contacts?link=customer_of', <ContactsPage search={{ link: 'customer_of' }} />);
    expect((await screen.findByText('Ada Sample')).closest('a')?.getAttribute('href')).toBe('/library/contacts?link=customer_of&panel=c1');
    fireEvent.change(screen.getByRole('textbox', { name: 'Search contacts' }), { target: { value: 'seed' } });
    await waitFor(() => expect(router.state.location.search).toMatchObject({ q: 'seed', link: 'customer_of' }));
  });
});

describe('a contact beside the list', () => {
  it('takes a note for the company, or for the person alone @s786', async () => {
    const sent = serve(() => ({ id: 'n1', rows: [], next: null }));
    seed(card({ owner: 'human:me' }));
    at('/library/contacts?panel=c1', <ContactsPage search={{ panel: 'c1' }} />);
    const box = await screen.findByRole('textbox', { name: 'Add a note' });
    fireEvent.change(box, { target: { value: 'Call before noon' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add the note' }));
    fireEvent.change(box, { target: { value: 'On leave in May' } });
    fireEvent.click(screen.getByRole('button', { name: 'Only me' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add the note' }));
    await waitFor(() => expect(writes(sent)).toHaveLength(2));
    expect(writes(sent).map((x) => x.body)).toEqual([
      { ref: 'c1', body: 'Call before noon', audience: 'company' },
      { ref: 'c1', body: 'On leave in May', audience: 'me' },
    ]);
  });

  it('does not carry an unsent note to another contact', async () => {
    serve(() => ({ rows: [], next: null, types: [], counts: [] }));
    seed(card());
    queryClient.setQueryData(cardQuery('c2').queryKey, card({ id: 'c2', name: 'Bo Sample' }));
    function CurrentContact() {
      return <ContactsPage search={contactsSearch(useSearch({ strict: false }))} />;
    }
    const router = at('/library/contacts?panel=c1', <CurrentContact />);
    fireEvent.change(await screen.findByRole('textbox', { name: 'Add a note' }), { target: { value: 'Unsaved note' } });
    await act(() => router.navigate({ to: '/library/contacts', search: { panel: 'c2' } }));
    const panel = await screen.findByRole('complementary', { name: 'Bo Sample' });
    expect((within(panel).getByRole('textbox', { name: 'Add a note' }) as HTMLInputElement).value).toBe('');
  });

  it('a person has Rules too, and the threads that name them sit in Links @s786', async () => {
    serve((url) =>
      url.startsWith('/api/v2/entities/rules')
        ? { rules: [] }
        : url.startsWith('/api/v2/threads/search')
          ? { hits: [{ thread_id: 'th1', title: 'Spring order', excerpt: '', created_at: null }] }
          : { rows: [], next: null },
    );
    seed(card());
    at('/library/contacts?panel=c1', <ContactsPage search={{ panel: 'c1' }} />);
    expect(await screen.findByText('None apply')).toBeTruthy();
    expect((await screen.findByText('Spring order')).closest('a')?.getAttribute('href')).toBe('/threads/th1');
    expect(screen.getByText('Links')).toBeTruthy();
  });

  it('shows the rules that apply to a place, a pill only for Block @s786', async () => {
    const rules = [
      { text: 'Price lists go to Finance', effect: 'escalate' },
      { text: 'No signs on the green', effect: 'block' },
    ];
    serve((url) => (url.startsWith('/api/v2/entities/rules') ? { rules } : url.startsWith('/api/v2/entities/self') ? { id: 'us', name: 'Sample Co', operates_in: [] } : { rows: [], next: null }));
    seed(card({ type: 'place', place: { kind: 'county', governing_body: '', shared: false } }));
    at('/library/contacts?type=place&panel=c1', <ContactsPage search={{ type: 'place', panel: 'c1' }} />);
    expect(await screen.findByText('Price lists go to Finance')).toBeTruthy();
    expect(screen.getByText('Ask').closest('.pill')).toBeNull();
    expect(screen.getByText('Block').closest('.pill')).toBeTruthy();
  });

  it('shows a place’s kind, what it is in, its bodies, what sits in it, and why its rules bind us @s786 @s810', async () => {
    serve((url) =>
      url.startsWith('/api/v2/entities/self')
        ? { id: 'us', name: 'Sample Co', operates_in: [{ id: 'p1', name: 'Fern County' }] }
        : url.startsWith('/api/v2/entities/rules')
          ? { rules: [] }
          : { rows: [], next: null },
    );
    const link = (id: string, key: string, name: string, from: string, other: [string, string, string], inverse: string | null = null) => ({
      id,
      link_key: key,
      link_name: name,
      inverse_name: inverse,
      from_entity_id: from,
      to_entity_id: from === 'p1' ? other[0] : 'p1',
      other_id: other[0],
      other_name: other[1],
      other_type: other[2],
    });
    seed(
      card({
        id: 'p1',
        type: 'place',
        name: 'Fern County',
        place: { kind: 'county', governing_body: 'Fern County Board', shared: true },
        links: [
          link('l1', 'located_in', 'Located in', 'p1', ['p0', 'Sample State', 'place']),
          link('l2', 'regulates', 'Regulates', 'o9', ['o9', 'Water Office', 'organization'], 'Regulated by'),
          link('l3', 'located_in', 'Located in', 'p2', ['p2', 'Fern Town', 'place']),
          link('l4', 'located_in', 'Located in', 'o5', ['o5', 'Seed Depot', 'organization']),
        ],
      }),
    );
    at('/library/contacts?type=place&panel=p1', <ContactsPage search={{ type: 'place', panel: 'p1' }} />);
    expect(await screen.findByText('County')).toBeTruthy();
    expect(screen.getByText('Sample State').closest('a')).toBeTruthy();
    expect(screen.getByText('Fern County Board')).toBeTruthy();
    expect(await screen.findByText('We operate here, Shared')).toBeTruthy();
    expect(screen.getByText('Located in')).toBeTruthy();
    for (const name of ['Bodies', 'Places inside', 'Located here', 'Why it applies']) expect(screen.getByText(name)).toBeTruthy();
    expect(screen.getByText('Water Office')).toBeTruthy();
    expect(screen.getByText('Regulated by')).toBeTruthy();
    expect(screen.getByText('Fern Town')).toBeTruthy();
    expect(screen.getByText('Seed Depot')).toBeTruthy();
    expect(screen.getByText('Sample Co')).toBeTruthy();
    expect(await screen.findByText('None apply')).toBeTruthy();
  });
});
