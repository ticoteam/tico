import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusal, run } from '@/actions';
import type { ApiTool, ToolIndexRow, WebsiteTool } from '@/api/schema';
import { meQuery, useDirectory, useIdentities } from '@/data';
import { Button, FillContext } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Field, SettledSearch } from '@/kit/Field';
import { IconButton } from '@/kit/IconButton';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Link } from '@/kit/Link';
import { Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import { Segmented } from '@/kit/Segmented';
import { Switch } from '@/kit/Switch';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { GithubConnection } from '@/features/start/exports';
import { RequestCard } from '@/features/task/exports';
import { flowQuery, type FlowRequest } from '@/features/tasks/exports';
import { BrowserDialog } from '@/features/team/exports';
import { motionLevel } from '@/motion';
import { FilterRow, ListAndItem, PageMore, Section } from '@/pagekinds';
import { AddAccountDialog, AddDialog, ConnectDialog, ReplaceLoginDialog, type Adding } from './AddTool';
import { CodeDialog, Confirm, EditApiDialog, ExpiryDialog, PasteDialog, RevealDialog, SettingDialog, SitesDialog } from './ToolDialogs';
import { Face, Held, idsAndNames, KindTile, More, press, when } from './parts';
import {
  apiToolQuery,
  FUNCTIONS,
  functionLabel,
  teamsQuery,
  toolGuidesQuery,
  toolsQuery,
  vaultQuery,
  websiteToolQuery,
  type StoredKey,
  type ToolGuideRow,
  type ToolOrigin,
} from './queries';
import { AddressOne, CompanyAddress } from './ToolLetters';
import { EmailView, hasWho, InboxView, KeyView, MailboxView, MessagesView, NumbersView, ServiceView, subjectOf, WebhookView, WhoMenu } from './ToolMore';
import { MayFacts, useSending } from './ToolSettings';
import { AddSomeone, bad, Code, deliveryOf, Dim, KIND, Proxied, ToolPage, toolHref, UseRow, WhoRow } from './ToolShell';
import { GuideView } from './ToolGuide';
import { useGithubReturn } from './githubReturn';
import type { ToolsSearch } from './search';
import './library.css';

export { KIND } from './ToolShell';

/* Tools (tools.js toolsScreen, detail): the requests that wait on you, the tools by vendor (In use, Unassigned, and the
   Everyone tools a person may ask for), and Find or connect. Every tool is one page (ToolShell.tsx ToolPage): what it
   is, how it connects, who may use it, what it can do, recent use; a vendor's page holds its connections, each with its
   own access list. A lock means Tico holds the key. A key is only ever sent, never shown: its row shows a mask. */

const held = (r: ToolIndexRow) => r.kind === 'api' && r.delivery === 'proxy';

const host = (url: string) => url.replace(/^https?:\/\//, '').split('/')[0];

/** The rows the filter keeps: one kind, and (with `needs`) only those that need someone. */
export const narrow = (rows: ToolIndexRow[], s: Pick<ToolsSearch, 'kind' | 'needs'>) => rows.filter((r) => (!s.kind || r.kind === s.kind) && (!s.needs || !!bad(r)));

/** One row of the list: a tool, or a stored key no tool holds. */
export interface Entry {
  id: string;
  name: string;
  kind: string;
  lock: boolean;
  inUse: boolean;
  problem: string | null;
  /** A state shown beside it that is not a problem, such as a tool named in setup reading Not connected. */
  state?: string | null;
  /** An Everyone tool the reader holds nothing on: they may ask for an agent's access to it. */
  requestable?: boolean;
  /** Its vendor, which its registry guide is filed under. */
  vendor?: string | null;
  /** From the registry: one line on what it is for, its category, and how many agents use it. */
  summary?: string | null;
  category?: string | null;
  uses?: number;
  origin?: ToolOrigin;
}
const toolEntry = (r: ToolIndexRow): Entry => ({
  id: r.id,
  name: r.name,
  kind: r.kind,
  lock: held(r),
  // A tool named in setup is a name only: nobody uses it until it is connected.
  inUse: r.kind !== 'named' && r.who_total > 0,
  problem: bad(r),
  state: r.kind === 'named' ? r.status.text : null,
  requestable: !!r.requestable,
  vendor: r.vendor,
});

/** One row a vendor: two or more of a vendor's tools are one row that opens its page (`vendor:<id>`); a lone one stays
    itself. Only the rows given are grouped, so a row the reader may not see never joins one. A tool named in setup is
    never grouped: Google Calendar and Google Drive are two picks, each with its own Connect. */
export function byVendor(rows: ToolIndexRow[]): Entry[] {
  const of = new Map<string, ToolIndexRow[]>();
  for (const r of rows) if (r.vendor && r.kind !== 'named') of.set(r.vendor, [...(of.get(r.vendor) ?? []), r]);
  const out: Entry[] = [];
  for (const [vendor, list] of of) {
    if (list.length < 2) continue;
    const kinds = new Set(list.map((r) => r.kind));
    out.push({
      id: `vendor:${vendor}`,
      name: list[0]?.vendor_name || vendor,
      kind: kinds.size === 1 ? (list[0]?.kind ?? 'api') : 'key',
      lock: list.some(held),
      inUse: list.some((r) => r.who_total > 0),
      problem: list.map(bad).find(Boolean) ?? null,
      requestable: list.every((r) => r.requestable),
      vendor,
    });
  }
  return [...out, ...rows.filter((r) => !r.vendor || r.kind === 'named' || (of.get(r.vendor)?.length ?? 0) < 2).map(toolEntry)];
}
/** A stored key no tool holds: its own row, a Key, in use while it is given to someone. */
const keyEntry = (k: StoredKey): Entry => ({ id: `key:${k.id}`, name: k.name, kind: 'key', lock: k.stored, inUse: k.grants.length > 0, problem: k.stored ? null : 'No value' });
/** The registry onto the list, by vendor: a vendor's row (its one connection, or its group) gets its summary, category
    and users and opens its page (`vendor:<id>`: its guide, each connection a click on). An Everyone tool the reader
    holds nothing on still opens Request access. Of `extra`, a vendor no row the reader sees belongs to, and a tool
    built here, is a row of its own. A tool named in setup keeps its own page, where Connect is. */
export function withGuides(entries: Entry[], guides: readonly ToolGuideRow[], extra: readonly ToolGuideRow[] = []): Entry[] {
  const of = new Map(guides.filter((g) => g.origin !== 'built').map((g) => [g.slug, g]));
  const met = new Set<string>();
  const out = entries.map((e) => {
    const g = e.vendor && e.kind !== 'named' ? of.get(e.vendor) : undefined;
    if (!g) return e;
    met.add(g.slug);
    return { ...e, id: e.requestable ? e.id : `vendor:${g.slug}`, summary: g.summary, category: g.category, uses: g.used_by, origin: g.origin };
  });
  for (const g of extra) {
    if (met.has(g.slug)) continue;
    const built = g.origin === 'built';
    out.push({
      id: `${built ? 'built' : 'vendor'}:${g.slug}`,
      name: g.name,
      kind: built ? 'built' : 'vendor',
      lock: false,
      inUse: g.used_by > 0,
      problem: null,
      vendor: built ? null : g.slug,
      summary: g.summary,
      category: g.category,
      uses: g.used_by,
      origin: g.origin,
    });
  }
  return out;
}

/** Email while no mailbox is on the list: a row of its own, so connecting Google starts from the list (it opens Email,
    `tool=mailbox`). Once a mailbox is connected the mailboxes are its rows, and Email settings is in the head's ⋯. */
export const EMAIL_ENTRY: Entry = { id: 'mailbox', name: 'Email', kind: 'mailbox', lock: false, inUse: false, problem: null, summary: 'Connect Google mail and calendar' };
const EMAIL_WORDS = ['email', 'gmail', 'google', 'mail'];

/** Something wrong first, then by name. */
export const order = (a: Entry, b: Entry) => Number(!!b.problem) - Number(!!a.problem) || a.name.localeCompare(b.name);

export function ToolsPage({ search }: { search: ToolsSearch }) {
  const { data: tools } = useSuspenseQuery(toolsQuery);
  const githubProblem = useGithubReturn(search);
  // The settled words are the address's `q` (Back, a link and Tico set them too).
  const w = (search.q ?? '').trim().toLowerCase();
  // Keys no tool holds, for those who may see the vault (anyone else gets none, quietly).
  const loose = (useQuery(vaultQuery).data?.credentials ?? []).filter((k) => !k.tool_id);
  const teams = useQuery(teamsQuery).data ?? [];
  const known = useDirectory(idsAndNames);
  const same = (x: string) => known?.[x]?.id ?? x;
  const who = search.who;
  const all = tools.rows;
  // Guides add rows in sort order. Avoid moving links under the pointer on the first load.
  const { data: guides = [], isPending: loadingGuides } = useQuery(toolGuidesQuery);
  const summaryOf = new Map(guides.map((g) => [g.slug, g.summary]));
  const rows = narrow(all, search).filter(
    (r) =>
      (!w || [r.name, r.detail, r.vendor_name, r.vendor && summaryOf.get(r.vendor)].some((x) => (x ?? '').toLowerCase().includes(w))) &&
      // `who` may be missing from an older index row.
      (!who || hasWho((r.who as ToolIndexRow['who'] | undefined)?.map(subjectOf) ?? [], who, teams, same)),
  );
  const keys = loose.filter(
    (k) =>
      !search.origin &&
      !search.category &&
      (!search.kind || search.kind === 'key') &&
      (!search.needs || !k.stored) &&
      (!w || [k.name, k.env, k.source].some((x) => (x ?? '').toLowerCase().includes(w))) &&
      (!who || hasWho(k.grants.map((g) => g.subject), who, teams, same)),
  );
  // A registry row of its own only while no filter of the index's (kind, needs you, who) is on.
  const alone = !search.kind && !search.needs && !who;
  const showSocial = alone && search.origin !== 'vendor' && !search.category &&
    (!w || 'social posts and replies'.includes(w));
  const found = alone ? guides.filter((g) => !w || [g.name, g.summary].some((x) => (x ?? '').toLowerCase().includes(w))) : [];
  const email =
    !all.some((r) => r.kind === 'mailbox') &&
    alone &&
    !search.origin &&
    !search.category &&
    (!w || EMAIL_WORDS.some((x) => x.includes(w) || w.includes(x)));
  const shown = [...withGuides(byVendor(rows), guides, found), ...keys.map(keyEntry), ...(email ? [EMAIL_ENTRY] : [])]
    .filter(
      (e) =>
        // Vendors: what has a vendor (never a webhook, a mailbox or a stored key); Built here: the registry's own.
        (!search.origin || (search.origin === 'built' ? e.origin === 'built' : !!e.vendor && e.origin !== 'built')) &&
        (!search.category || e.category === search.category),
    )
    .sort(order);
  const cards = useCards();
  const open = search.tool;
  const [adding, setAdding] = useState<Adding | null>(null);
  const [finding, setFinding] = useState(false);
  // Needs you, the one queue, filtered to tools: a key card, a key proposal, an agent's access request for a tool.
  const requests = toolRequests(useQuery(flowQuery).data?.requests);
  const kinds = [...new Set([...all.map((r) => r.kind as string), ...(loose.length ? ['key'] : [])])].sort((a, b) => (KIND[a] ?? a).localeCompare(KIND[b] ?? b));
  const keep = { kind: search.kind, needs: !!search.needs, origin: search.origin, category: search.category, q: search.q };
  const filter = (change: Partial<typeof keep>) => void press('tools.filter', { ...keep, ...change });
  // The job functions in their order, then any other category a guide has (`code`), and the one filtered on.
  const had = new Set([...guides.map((g) => g.category), search.category].filter((c): c is string => !!c));
  const categories = [...FUNCTIONS.filter((f) => had.has(f)), ...[...had].filter((c) => !(FUNCTIONS as readonly string[]).includes(c)).sort()];
  const filterWho = (next?: string) => void press('tools.filterWho', next ? { who: next } : {});
  // Who has access: the teams, then everyone a tool or a key is given to.
  const people = new Map<string, string>();
  for (const r of all) for (const p of (r.who as ToolIndexRow['who'] | undefined) ?? []) if (p.kind !== 'group') people.set(same(subjectOf(p)), p.name);
  for (const k of loose) for (const g of k.grants) if (/^(human|bot):/.test(g.subject)) people.set(same(g.subject), known?.[g.subject]?.name ?? g.subject);
  const whoList = [...people].map(([subject, name]) => ({ subject, name })).sort((a, b) => a.name.localeCompare(b.name));
  const whoName = who && (who.startsWith('group:') ? teams.find((g) => `group:${g.id}` === who)?.name : (people.get(same(who)) ?? known?.[who]?.name));
  const filters = [
    ...(search.needs ? [{ label: 'Needs setup', onClear: () => filter({ needs: false }) }] : []),
    ...(search.origin ? [{ label: search.origin === 'built' ? 'Built here' : 'Vendors', onClear: () => filter({ origin: undefined }) }] : []),
    ...(search.category ? [{ label: functionLabel(search.category), onClear: () => filter({ category: undefined }) }] : []),
    ...(search.kind ? [{ label: KIND[search.kind] ?? search.kind, onClear: () => filter({ kind: undefined }) }] : []),
    ...(who ? [{ label: whoName || 'Who has access', onClear: () => filterWho() }] : []),
  ];

  const group = (name: string, list: Entry[]) =>
    list.length > 0 && (
      <Section name={name} count={list.length}>
        {list.map((e) => (
          <Row key={e.id} className={e.inUse ? 'tl-row trow' : 'tl-row trow is-off'} title={e.name} href={toolHref(e.id, search)} selected={e.id === open} target={`tool:${e.id}`}>
            <KindTile kind={e.kind} />
            <span className="trow-name">
              <span className="row-title">{e.name}</span>
              {e.lock && e.kind !== 'key' && <Held />}
              {e.summary && <span className="row-ctx trow-sum">{e.summary}</span>}
            </span>
            {e.problem ? (
              <Pill>{e.problem}</Pill>
            ) : e.state ? (
              <span className="row-ctx">{e.state}</span>
            ) : e.uses ? (
              <span className="row-fig" title={`Used by ${e.uses}`}>
                {e.uses}
              </span>
            ) : (
              <span />
            )}
          </Row>
        ))}
      </Section>
    );

  return (
    <>
      <ListAndItem
        title="Apps"
        path="/library/tools"
        className="lib tools"
        actions={
          <>
            <Menu trigger={<IconButton icon="filter" label="Filter tools" on={filters.length > 0} data-phone />}>
              <MenuItem
                label="All tools"
                on={!filters.length}
                onSelect={() => {
                  void press('tools.filter', { q: search.q });
                  if (who) filterWho();
                }}
              />
              <MenuItem label="Needs setup" on={!!search.needs} onSelect={() => filter({ needs: !search.needs })} />
              <MenuRule />
              <MenuItem label="Vendors" on={search.origin === 'vendor'} onSelect={() => filter({ origin: search.origin === 'vendor' ? undefined : 'vendor' })} />
              <MenuItem label="Built here" on={search.origin === 'built'} onSelect={() => filter({ origin: search.origin === 'built' ? undefined : 'built' })} />
              {categories.length > 0 && (
                <MenuSub label="Category">
                  {categories.map((c) => (
                    <MenuItem key={c} label={functionLabel(c)} on={c === search.category} onSelect={() => filter({ category: c === search.category ? undefined : c })} />
                  ))}
                </MenuSub>
              )}
              <MenuRule />
              {kinds.map((k) => (
                <MenuItem key={k} label={KIND[k] ?? k} on={k === search.kind} onSelect={() => filter({ kind: k === search.kind ? undefined : k })} />
              ))}
              <WhoMenu who={who} teams={teams} people={whoList} onPick={filterWho} />
            </Menu>
            {/* A wide list's head has the plus; a phone's has Add, its one filled button (tools.js phone). */}
            {cards ? (
              <Button variant="primary" aria-label="Add tool" data-phone onClick={() => setFinding(true)}>
                Add
              </Button>
            ) : (
              <IconButton icon="plus" label="Add tool" onClick={() => setFinding(true)} />
            )}
          </>
        }
        more={
          <PageMore>
            <MenuItem label="Messages" onSelect={() => void press('tools.open', { tool: 'messages' })} />
            {SETTINGS.map(([tool, label]) => (
              <MenuItem key={tool} label={label} onSelect={() => void press('tools.open', { tool })} />
            ))}
          </PageMore>
        }
        open={!!open}
        state={loadingGuides ? 'loading' : !all.length && !loose.length && !guides.length && !requests.length ? 'empty' : 'ready'}
        empty={{
          title: 'No tools yet',
          action: (
            <>
              <Button variant="primary" onClick={() => setFinding(true)}>Add tool</Button>
              {showSocial && <Link href="/settings/social">Social settings</Link>}
            </>
          ),
        }}
        search={
          <>
            <SettledSearch label="Find a tool" value={search.q ?? ''} onSettle={(q) => filter({ q: q || undefined })} placeholder="Find a tool" wide />
            <FilterRow filters={filters} />
          </>
        }
        list={
          <div className="tools-list">
            {/* A phone shows the list until a tool opens: the requests come first in it. */}
            {cards && requests.length > 0 && <Requests items={requests} />}
            {showSocial && <Row title="Social" className="tl-row trow" href="/settings/social">
              <KindTile kind="social" />
              <span className="row-title">Social</span>
              <span className="row-ctx">Settings</span>
            </Row>}
            {group(
              'In use',
              shown.filter((e) => e.inUse && !e.requestable),
            )}
            {group(
              'Named in setup',
              shown.filter((e) => e.kind === 'named' && !e.inUse && !e.requestable),
            )}
            {group(
              'Unassigned',
              shown.filter((e) => e.kind !== 'named' && !e.inUse && !e.requestable),
            )}
            {group(
              'Everyone',
              shown.filter((e) => e.requestable),
            )}
            {!shown.length && !showSocial && <Empty title="Nothing matches" />}
          </div>
        }
        conversation={
          open ? (
            <Tool key={open} id={open} row={all.find((r) => r.id === open)} problem={open === 'github' ? githubProblem : null} />
          ) : (
            <section className="tool is-empty" aria-label="Tools">
              <header className="conv-head tool-head">
                <span className="grow" />
              </header>
              <div className="conv-body tool-body" data-scroll>
                {/* a phone has them atop the list */}
                {cards ? null : requests.length ? <Requests items={requests} /> : <Empty title="Select a tool" />}
              </div>
            </section>
          )
        }
      />
      {finding && (
        <ConnectDialog
          onClose={() => setFinding(false)}
          onKind={(k) => {
            setFinding(false);
            setAdding(k);
          }}
        />
      )}
      {adding && <AddDialog adding={adding} onClose={() => setAdding(null)} />}
    </>
  );
}

/** The requests Tools answers: a key card, a key proposal, and an agent's access request for a tool (not a repository). */
const toolRequests = (items: readonly FlowRequest[] = []) =>
  items.filter((it) => it.kind === 'key' || it.kind === 'key_drop' || (it.kind === 'access' && it.access?.resource_type === 'tool'));

/** What waits on you about tools, each answered in its card (the Needs you request cards); the first card's button is the
    page's one filled button. */
function Requests({ items }: { items: readonly FlowRequest[] }) {
  return (
    <Section name="Requests" count={items.length} target="tools:requests">
      <div className="tool-requests">
        {items.map((it, i) => (
          <FillContext key={it.id} value={i === 0}>
            <RequestCard it={it} />
          </FillContext>
        ))}
      </div>
    </Section>
  );
}

/** The company's settings for each kind of mail, on the tool they belong to (the old Tools › Settings). */
const SETTINGS = [
  ['mailbox', 'Email settings'],
  ['number', 'Number requests'],
  ['address', 'Letter settings'],
] as const;

/** The open tool: which kind fills the one page. */
function Tool({ id, row, problem }: { id: string; row: ToolIndexRow | undefined; problem?: string | null }) {
  const at = id.indexOf(':');
  const kind = at > 0 ? id.slice(0, at) : id;
  const key = at > 0 ? id.slice(at + 1) : '';
  const mailbox = (row as { mailbox_id?: string } | undefined)?.mailbox_id;
  // Keyed by the tool: a draft on one never carries over to the next.
  if ((kind === 'vendor' || kind === 'built') && key) return <GuideView key={id} slug={key} origin={kind} />;
  if (kind === 'api' && row?.requestable) return <RequestView id={key} row={row} />;
  if (kind === 'api') return <ApiToolView id={key} row={row} />;
  if (kind === 'website') return <WebsiteView id={key} row={row} />;
  if (kind === 'key' && key) return <KeyView cid={key} />;
  if (kind === 'declared' && row) return <ServiceView row={row} />;
  if (kind === 'mailbox' && mailbox && row) return <MailboxView id={mailbox} row={row} />;
  if (kind === 'mailbox' && !key) return <EmailView />;
  if (kind === 'number' && !key) return <NumbersView />;
  if (kind === 'tico' || kind === 'number') return <InboxView inbox={key} row={row} number={kind === 'number'} />;
  if (kind === 'address') return key ? <AddressOne id={key} /> : <CompanyAddress row={row} />;
  if (kind === 'messages') return <MessagesView />;
  if (kind === 'webhook' && key) return <WebhookView id={key} row={row} />;
  if (kind === 'named' && row) return <NamedView row={row} />;
  return <PlainView row={row} kind={kind} problem={problem} />;
}

/* ---------------------------------------------------------------- an Everyone tool the reader may ask for */

/** An Everyone tool a person holds nothing on: its name alone, and Request access for an agent. */
function RequestView({ id, row }: { id: string; row: ToolIndexRow }) {
  const [asking, setAsking] = useState(false);
  return (
    <ToolPage
      name={row.name}
      kind="api"
      row={row}
      target={`tool:api:${id}`}
      bare
      fill={
        <Button variant="primary" onClick={() => setAsking(true)}>
          Request access
        </Button>
      }
    >
      {asking && <RequestDialog tool={id} name={row.name} onClose={() => setAsking(false)} />}
    </ToolPage>
  );
}

/** Which agent, at which level, and why: the request goes to whoever can grant it (granted at once when it can be). */
function RequestDialog({ tool, name, onClose }: { tool: string; name: string; onClose: () => void }) {
  const agents = (useIdentities()?.actors ?? []).filter((a) => a.kind === 'agent');
  const [agent, setAgent] = useState('');
  const [level, setLevel] = useState<'read' | 'read_write'>('read');
  const [why, setWhy] = useState('');
  const [busy, setBusy] = useState(false);
  const ask = async () => {
    setBusy(true);
    const r = await run('tools.requestAccess', { tool, agent, level, why: why.trim() || undefined }, { via: 'click' });
    setBusy(false);
    toast(r.ok ? { text: r.did ?? 'Asked', name } : refusal(r, 'Not asked'));
    if (r.ok) onClose();
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Request access to ${name}`}
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!agent || busy} onClick={() => ask()}>
            Request
          </Button>
        </>
      }
    >
      <Select label="Agent" options={agents.map((a) => ({ value: a.id, label: a.name }))} value={agent} onValueChange={setAgent} />
      <Segmented
        label="Level"
        options={[
          { value: 'read', label: 'Read' },
          { value: 'read_write', label: 'Read and write' },
        ]}
        value={level}
        onValueChange={setLevel}
      />
      <Field label="Why" value={why} onValueChange={setWhy} placeholder="Optional" />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- an API or MCP tool */

type Key = ApiTool['keys'][number];
type ApiDialog = { is: 'edit' | 'paste' } | { is: 'setting'; setting: NonNullable<ApiTool['settings']>[number] | null } | { is: 'expiry' | 'reveal'; key: Key };

function ApiToolView({ id, row }: { id: string; row: ToolIndexRow | undefined }) {
  const q = useQuery(apiToolQuery(id));
  const actors = useIdentities()?.actors ?? [];
  const [keyFor, setKeyFor] = useState<Key | 'new' | null>(null);
  const [connecting, setConnecting] = useState(false);
  const [dialog, setDialog] = useState<ApiDialog | null>(null);
  const [allNames, setAllNames] = useState(false);
  const t = q.data;
  const mcp = t?.mcp ?? null;
  const address = host(mcp?.url ?? t?.tool.base_url ?? '');
  const name = t?.tool.name ?? row?.name ?? 'Tool';
  const problem = t && (t.status.tone === 'fail' ? t.status.text : null);
  const oauth = mcp?.auth === 'oauth';
  const manage = !!t?.can_manage;
  const last = t?.checks[0];
  const names = mcp?.names ?? [];
  // Read bots may call a tool its server marks read-only, or one an administrator marked Only reads.
  const vendorReads = new Set(mcp?.read_only_names ?? []);
  const marks = new Map((mcp?.only_reads ?? []).map((m) => [m.name, m]));
  const unlisted = (mcp?.only_reads ?? []).filter((m) => !m.listed);
  // A mark is used only while active: the vendor still lists it and no check dropped it since (then it needs marking again).
  const isActive = (m: { listed: boolean; active?: boolean } | undefined) => !!m && (m.active ?? m.listed);
  const activeMarks = (mcp?.only_reads ?? []).filter(isActive).length;
  const markOnly = (n: string, on: boolean) => void press('tools.setOnlyReads', { tool: id, name: n, on }, 'Not saved');
  const reads = (n: string) => {
    if (vendorReads.has(n)) return <Pill>Read-only (vendor)</Pill>;
    const m = marks.get(n);
    if (manage && m && !m.listed) return <Button variant="quiet" aria-label={`Remove ${n} mark`} onClick={() => markOnly(n, false)}>Remove</Button>;
    if (manage) return <Switch label={`${n}: Only reads`} labelHidden checked={isActive(m)} onCheckedChange={(on) => markOnly(n, on)} />;
    if (!m || !isActive(m)) return null;
    return <Pill title={m.at ? `Marked ${when(m.at)}` : undefined}>{m.by ? `Only reads (marked by ${actors.find((a) => a.id === m.by)?.name ?? m.by})` : 'Only reads'}</Pill>;
  };
  const showList = () => {
    setAllNames(true);
    document.querySelector(`[data-target="tool-can:api:${id}"]`)?.scrollIntoView({ behavior: motionLevel() === 'off' ? 'auto' : 'smooth' });
  };

  // One tap where the server signs in for us; a key otherwise.
  const connect = async () => {
    if (!oauth) return setKeyFor(t?.keys[0] ?? 'new');
    setConnecting(true);
    const r = await run('tools.connect', { tool: id }, { via: 'click' });
    if (!r.ok) {
      setConnecting(false);
      toast(refusal(r, 'Not connected'));
    }
  };
  return (
    <ToolPage
      name={name}
      kind="api"
      kindWord={mcp ? KIND.mcp : 'API key'}
      mcp={!!mcp}
      lock={!!t && t.tool.delivery === 'proxy' && t.keys.length > 0}
      problem={problem}
      q={q}
      target={`tool:api:${id}`}
      onRename={manage ? (next) => void press('tools.editApi', { tool: id, name: next }, 'Not renamed') : undefined}
      fill={
        manage &&
        (!t?.keys.length || problem) && (
          <Button variant="primary" busy={connecting} disabled={connecting} onClick={() => connect()} data-target={`tool-connect:api:${id}`}>
            {t?.keys.length && !oauth ? 'Replace key' : 'Connect'}
          </Button>
        )
      }
      more={
        manage && (
          <PageMore>
            <MenuItem label="Edit" onSelect={() => setDialog({ is: 'edit' })} />
            {!mcp && <MenuItem label="Add many keys" onSelect={() => setDialog({ is: 'paste' })} />}
            <MenuItem label="Add run setting" onSelect={() => setDialog({ is: 'setting', setting: null })} />
          </PageMore>
        )
      }
      about={
        t && (
          <>
            {address && (
              <LabelValue label="Address">
                <Code>{address}</Code>
              </LabelValue>
            )}
            {mcp?.tools != null && (
              <LabelValue label="Tools">
                <Button variant="quiet" onClick={showList}>
                  {[`${mcp.tools} tools`, mcp.read_only ? `${mcp.read_only} read-only` : '', activeMarks ? `${activeMarks} marked` : ''].filter(Boolean).join(', ')}
                </Button>
              </LabelValue>
            )}
            {t.settings?.map((s) => (
              <LabelValue key={s.id} label={s.name} onEdit={manage ? () => setDialog({ is: 'setting', setting: s }) : undefined}>
                {s.value}
              </LabelValue>
            ))}
          </>
        )
      }
      connects={
        t && (
          <>
            <Facts>
              {mcp?.signed_in_at && (
                <LabelValue label="Connected">
                  {mcp.signed_in_by && <Face actor={mcp.signed_in_by} />}
                  {when(mcp.signed_in_at)}
                </LabelValue>
              )}
              {!t.keys.length && !mcp?.signed_in_at && <LabelValue label="Connected">Not yet</LabelValue>}
              <LabelValue label="Default delivery">{deliveryOf({ kind: 'api', delivery: t.tool.delivery })}</LabelValue>
              {!mcp && t.keys.length > 0 && <LabelValue label="Key goes in">{t.tool.auth_scheme}</LabelValue>}
              {last && (
                <LabelValue label="Checked">
                  <Code>{last.status_code ? `${t.tool.check_path || 'Check'} → ${last.status_code}` : last.detail || (last.ok ? 'Works' : 'Failed')}</Code>{' '}
                  <Dim>{when(last.checked_at)}</Dim>
                </LabelValue>
              )}
            </Facts>
            {t.keys.map((k) => (
              <div key={k.id} className="row arow" title={k.name}>
                <span className="row-title">
                  {k.name} <Code>{k.preview}</Code>
                </span>
                {t.tool.delivery === 'proxy' && <Held />}
                {k.expires_on && <span className="arow-w">Expires {k.expires_on}</span>}
                {manage && <IconButton icon="edit" label="Replace key" size="sm" onClick={() => setKeyFor(k)} />}
                {/* Show key is offered to anyone who sees the key: the server lets whoever it is given to read it. */}
                <Menu trigger={<IconButton icon="more" label={`${k.name} options`} size="sm" />}>
                  <MenuItem label="Show key" onSelect={() => setDialog({ is: 'reveal', key: k })} />
                  {manage && k.expires_source !== 'vendor' && <MenuItem label="Set end date" onSelect={() => setDialog({ is: 'expiry', key: k })} />}
                  {(k.can_remove ?? manage) && (
                    <>
                      <MenuRule />
                      <MenuItem label="Remove key" onSelect={() => void press('tools.removeKey', { tool: id, key: k.id }, 'Not removed')} />
                    </>
                  )}
                </Menu>
              </div>
            ))}
          </>
        )
      }
      connectsActions={
        manage && (
          <>
            {!!t?.keys.length && <IconButton icon="refresh" label="Check now" size="sm" onClick={() => press('tools.check', { tool: id }, 'Not checked')} />}
            {!oauth && <IconButton icon="plus" label="Add key" size="sm" onClick={() => setKeyFor('new')} />}
          </>
        )
      }
      who={t?.access.map((a) => (
        <WhoRow
          key={a.subject}
          actor={a.kind === 'finance' ? null : a.subject}
          name={a.name}
          at={a.last_used_at}
          level={a.level}
          right={a.proxied_read && <Proxied />}
          onLevel={manage && !a.fixed ? (level) => void press('tools.setAccess', { tool: id, subject: a.subject, level }) : undefined}
        />
      ))}
      whoCount={t?.access.length || undefined}
      whoActions={
        manage && (
          <AddSomeone
            choices={actors.filter((a) => !t?.access.some((x) => x.subject === a.id))}
            onPick={(subject) => void press('tools.setAccess', { tool: id, subject, level: 'read' }, 'Not added')}
          />
        )
      }
      can={
        (names.length > 0 || unlisted.length > 0) && (
          <>
            {manage && <p className="tool-none">Agents at Read may call tools that only read. Only mark a tool you know only reads: agents at Read will be able to call it.</p>}
            {(allNames ? names : names.slice(0, 8)).map((n) => (
              <div key={n} className="row arow" title={n}>
                <span className="row-title is-code">{n}</span>
                {reads(n)}
              </div>
            ))}
            {!allNames && names.length > 8 && <More onClick={() => setAllNames(true)}>{`${names.length - 8} more`}</More>}
            {unlisted.map((m) => (
              <div key={m.name} className="row arow" title={m.name}>
                <span className="row-title is-code">{m.name}</span>
                <Dim>no longer listed, not used</Dim>
                {reads(m.name)}
              </div>
            ))}
          </>
        )
      }
      recent={t?.recent.map((r, n) => {
        const str = (k: string) => (typeof r[k] === 'string' ? (r[k] as string) : '');
        const what = str('method') ? `${str('method')} ${str('path')}${r.status_code ? ` → ${String(r.status_code)}` : ''}` : str('detail') || str('kind');
        return <UseRow key={String(r.id ?? n)} title={what} code result={str('result')} actor={str('bot') ? `bot:${str('bot')}` : str('actor') || null} at={str('at') || null} />;
      })}
    >
      {t && keyFor && <KeyDialog tool={id} name={name} keyRow={keyFor === 'new' ? null : keyFor} onClose={() => setKeyFor(null)} />}
      {t && dialog?.is === 'edit' && <EditApiDialog tool={id} settings={t.tool} onClose={() => setDialog(null)} />}
      {dialog?.is === 'paste' && <PasteDialog tool={id} onClose={() => setDialog(null)} />}
      {dialog?.is === 'setting' && <SettingDialog tool={id} setting={dialog.setting} onClose={() => setDialog(null)} />}
      {dialog?.is === 'expiry' && <ExpiryDialog tool={id} keyRow={dialog.key} onClose={() => setDialog(null)} />}
      {dialog?.is === 'reveal' && <RevealDialog credential={dialog.key.id} title={dialog.key.name} onClose={() => setDialog(null)} />}
    </ToolPage>
  );
}

/** Add or replace a key. The field only sends: a stored key is never read back, so it starts empty. */
function KeyDialog({ tool, name, keyRow, onClose }: { tool: string; name: string; keyRow: Key | null; onClose: () => void }) {
  const [value, setValue] = useState('');
  const [label, setLabel] = useState('');
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    const ok = await press('tools.setKey', { tool, key: keyRow?.id, name: keyRow ? undefined : label.trim() || undefined, value: value.trim() }, keyRow ? 'Not replaced' : 'Not added');
    setBusy(false);
    if (ok) onClose();
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={keyRow ? `Replace the ${name} key` : `Connect ${name}`}
      className="connect"
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!value.trim() || busy} onClick={() => save()}>
            {keyRow ? 'Replace' : 'Connect'}
          </Button>
        </>
      }
    >
      {!keyRow && <Field label="Name" value={label} onValueChange={setLabel} placeholder="Key" />}
      <Field label="Key" type="password" value={value} onValueChange={setValue} autoComplete="off" autoFocus wide />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- a website */

const VERB: Record<WebsiteTool['recent'][number]['verb'], string> = {
  open: 'Opened',
  reset: 'Reset the browser for',
  type: 'Typed on',
  fill: 'Filled in',
  copy: 'Copied from',
  code: 'Got a sign-in code for',
  needs_you: 'Needed you on',
  control: 'Took over',
  sign_in: 'Signed in to',
  download: 'Downloaded from',
  upload: 'Uploaded to',
};

type Account = WebsiteTool['accounts'][number];
type SiteDialog = { is: 'sites' | 'delete' | 'add' } | { is: 'password' | 'code' | 'browse'; account: string } | { is: 'remove' | 'replace'; account: Account };

function WebsiteView({ id, row }: { id: string; row: ToolIndexRow | undefined }) {
  const q = useQuery(websiteToolQuery(id));
  const actors = useIdentities()?.actors ?? [];
  const teams = useQuery(teamsQuery).data ?? [];
  const [dialog, setDialog] = useState<SiteDialog | null>(null);
  const t = q.data;
  const name = t?.tool.name ?? row?.name ?? 'Website';
  const label = (a: Account) => a.username || a.holder?.name || 'Account';
  // Who may use each shared account: a person, an agent, a team or every agent; given here or taken away.
  const editable = (a: Account) => a.can_manage && a.kind === 'shared';
  const accounts = t?.accounts ?? [];
  const many = accounts.length > 1;
  const give = (a: Account, subject: string) => press('tools.setAccountAccess', { tool: id, account: a.id, subject, on: true }, 'Not added');
  const choices = (a: Account) => {
    const has = new Set(a.access.map((p) => p.subject));
    return [
      ...(a.all_bots ? [] : [{ id: 'bots', name: 'All agents' }]),
      ...teams.filter((g) => !has.has(`group:${g.id}`)).map((g) => ({ id: `group:${g.id}`, name: g.name })),
      ...actors.filter((x) => !has.has(x.id)),
    ].map((c) => <MenuItem key={c.id} label={c.name} onSelect={() => give(a, c.id)} />);
  };
  const open = accounts.filter(editable);
  return (
    <ToolPage
      name={name}
      kind="website"
      lock={accounts.some((a) => a.has_password)}
      problem={t?.status.tone === 'fail' ? t.status.label : null}
      q={q}
      target={`tool:website:${id}`}
      onRename={t?.can_manage ? (next) => void press('tools.editWebsite', { tool: id, name: next }, 'Not renamed') : undefined}
      more={
        t?.can_manage && (
          <PageMore>
            <MenuItem label="Delete website" onSelect={() => setDialog({ is: 'delete' })} />
          </PageMore>
        )
      }
      about={
        t && (
          <LabelValue label={t.tool.sites.length > 1 ? 'Sites' : 'Site'} onEdit={t.can_manage ? () => setDialog({ is: 'sites' }) : undefined}>
            <Code>{t.tool.sites.join(', ')}</Code>
          </LabelValue>
        )
      }
      connects={
        <Facts>
          {accounts.map((a) => (
            <LabelValue key={a.id} label="Account">
              {label(a)} <Dim>{a.kind === 'shared' ? 'Shared' : 'Own'}</Dim>{' '}
              <Button variant="quiet" onClick={() => setDialog({ is: 'replace', account: a })}>
                Replace login
              </Button>
              {a.can_open && (
                <Button variant="quiet" onClick={() => setDialog({ is: 'browse', account: a.id })}>
                  Open browser
                </Button>
              )}
              {((a.can_use && (a.has_password || a.has_totp)) || a.can_remove) && (
                <Menu trigger={<IconButton icon="more" label={`${label(a)} options`} size="sm" />}>
                  {a.can_use && a.has_password && <MenuItem label="Show password" onSelect={() => setDialog({ is: 'password', account: a.id })} />}
                  {a.can_use && a.has_totp && <MenuItem label="Show sign-in code" onSelect={() => setDialog({ is: 'code', account: a.id })} />}
                  {a.can_remove && (
                    <>
                      <MenuRule />
                      <MenuItem label="Remove account" onSelect={() => setDialog({ is: 'remove', account: a })} />
                    </>
                  )}
                </Menu>
              )}
            </LabelValue>
          ))}
          {accounts.some((a) => a.has_password) && (
            <LabelValue label="Password">
              <Code>••••••••</Code> <Held />
            </LabelValue>
          )}
          {accounts.some((a) => a.has_totp) && (
            <LabelValue label="Sign-in codes">
              Authenticator <Held />
            </LabelValue>
          )}
          {t && <LabelValue label="Default delivery">{deliveryOf({ kind: 'website' })}</LabelValue>}
          {t?.host && (
            <LabelValue label="Runs on">
              {t.host.label} <Dim>{t.host.online ? 'Online' : 'Offline'}</Dim>
            </LabelValue>
          )}
        </Facts>
      }
      connectsActions={<IconButton icon="plus" label="Add account" size="sm" onClick={() => setDialog({ is: 'add' })} />}
      who={accounts.flatMap((a) => [
        ...(a.all_bots ? [{ subject: 'bots', name: 'All agents', actor: null as string | null, via: false }] : []),
        ...a.access.map((p) => ({ subject: p.subject, name: p.name, actor: p.kind === 'group' ? null : p.subject, via: !!p.via?.length })),
      ].map((r) => (
        <WhoRow
          key={`${a.id}:${r.subject}`}
          actor={r.actor}
          name={r.name}
          right={many && <span className="row-ctx">{label(a)}</span>}
          onRemove={editable(a) && !r.via ? () => void press('tools.setAccountAccess', { tool: id, account: a.id, subject: r.subject, on: false }, 'Not removed') : undefined}
        />
      )))}
      whoActions={
        open.length > 0 && (
          <Menu trigger={<IconButton icon="plus" label="Add someone" size="sm" />}>
            {open.length === 1 && open[0]
              ? choices(open[0])
              : open.map((a) => (
                  <MenuSub key={a.id} label={label(a)}>
                    {choices(a)}
                  </MenuSub>
                ))}
          </Menu>
        )
      }
      recent={t?.recent.map((r) => <UseRow key={r.id} title={`${VERB[r.verb]} ${r.page}`} result={r.result} actor={r.who.subject} at={r.at} />)}
    >
      {dialog?.is === 'add' && <AddAccountDialog tool={id} onClose={() => setDialog(null)} />}
      {dialog?.is === 'replace' && <ReplaceLoginDialog tool={id} account={dialog.account} onClose={() => setDialog(null)} />}
      {t && dialog?.is === 'sites' && <SitesDialog tool={id} sites={t.tool.sites} onClose={() => setDialog(null)} />}
      {dialog?.is === 'password' && <RevealDialog credential={dialog.account} title="Password" onClose={() => setDialog(null)} />}
      {dialog?.is === 'code' && <CodeDialog tool={id} account={dialog.account} onClose={() => setDialog(null)} />}
      {dialog?.is === 'browse' && <BrowserDialog tool={id} account={dialog.account} title={name} onClose={() => setDialog(null)} />}
      {dialog?.is === 'remove' && (
        <Confirm
          title={`Remove ${label(dialog.account)}?`}
          description="Its login and who may use it go. This cannot be undone."
          label="Remove"
          onGo={() => press('tools.removeAccount', { tool: id, account: dialog.account.id }, 'Not removed')}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog?.is === 'delete' && (
        <Confirm
          title={`Delete ${name}?`}
          description="Its logins and who may use them go. This cannot be undone."
          label="Delete"
          onGo={() => press('tools.deleteWebsite', { tool: id }, 'Not deleted')}
          onClose={() => setDialog(null)}
        />
      )}
    </ToolPage>
  );
}

/* ---------------------------------------------------------------- a tool named in setup */

/** A tool the owner named in setup: its name, not connected, and Connect, which opens Add tool on its service. */
function NamedView({ row }: { row: ToolIndexRow }) {
  const [finding, setFinding] = useState(false);
  const [adding, setAdding] = useState<Adding | null>(null);
  return (
    <ToolPage
      name={row.name}
      kind={row.kind}
      row={row}
      target={`tool:${row.id}`}
      fill={
        <Button variant="primary" onClick={() => setFinding(true)}>
          Connect
        </Button>
      }
    >
      {finding && (
        <ConnectDialog
          vendor={row.service}
          onClose={() => setFinding(false)}
          onKind={(k) => {
            setFinding(false);
            setAdding(k);
          }}
        />
      )}
      {adding && <AddDialog adding={adding} onClose={() => setAdding(null)} />}
    </ToolPage>
  );
}

/* ---------------------------------------------------------------- Slack, GitHub, meetings... */

function PlainView({ row, kind, problem }: { row: ToolIndexRow | undefined; kind: string; problem?: string | null }) {
  const owner = useQuery(meQuery).data?.role === 'owner';
  const sending = useSending();
  // A mailbox the index lists without its own record (no mailbox_id): the company's rules, as MailboxView shows them.
  const mail = row?.kind === 'mailbox';
  // GitHub: the owner gets the App's own state and fixes; everyone else the plain state.
  const github = kind === 'github' && owner ? <GithubConnection /> : null;
  // A GitHub return that did not work (useGithubReturn): what happened, and the install when the App waits for it.
  const returned = problem && (
    <>
      <p className="t-read">{problem}</p>
      {!github && row?.kind === 'github' && row.status.tone === 'wait' && <Button onClick={() => press('tools.installGithub', {})}>Install</Button>}
    </>
  );
  return (
    <ToolPage
      name={row?.name ?? KIND[kind] ?? 'Tool'}
      kind={row?.kind ?? kind}
      row={row}
      problem={row && bad(row)}
      bare={!row && !returned && !github}
      target={`tool:${row?.id ?? kind}`}
      connects={
        (returned || github) && (
          <>
            {returned}
            {github}
          </>
        )
      }
      can={
        mail && (
          <>
            <MayFacts />
            {sending.facts}
          </>
        )
      }
      canActions={mail && sending.actions}
    >
      {/* The list has loaded (the page draws a tool only then): a tool it does not list is gone, or never was. */}
      {!row && !returned && !github && <Empty title="No such tool" />}
    </ToolPage>
  );
}
