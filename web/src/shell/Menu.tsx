import { Link, useLocation, useNavigate, type LinkProps } from '@tanstack/react-router';
import { createContext, use, useContext, useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { Avatar } from '@/kit/Avatar';
import { Icon, type IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { FlowMark } from '@/kit/FlowMark';
import { ContextMenu, Menu as Drop, MenuGroup, MenuItem, MenuRule } from '@/kit/Menu';
import { usePref } from '@/prefs';
import { recentMates, SECTIONS, sectionOf, TEAM_SEEN_PREF, TEAM_SORT_PREF, type Section, type TeamSort } from './desk/model';
import { revealTeam } from './orgTree';
import { usePhoneCards } from './phone';
import { useSheet } from './Sheet';
import './Menu.css';

/* The menu: a port of PK.menu and its rail in the design's system/shell.js, with the mock's classes. Its rows are the
   Inbox, Tasks and the rail's sections (desk/model.ts SECTIONS), each section's pages under it. Calendar holds Meetings,
   so there is no Meetings row. Pages a person cannot open are not drawn. Under the places,
   Team: the org chart and your DMs, with Message and Call beside it; every other conversation is the Inbox's Threads.
   No counts, dots or asks there: a face's thin ring while they work is its one signal. */

export type MenuRowId = 'fleet' | 'inbox' | 'tasks' | Section['id'];

export interface MenuCounts {
  /* what is left in the Inbox's main list, beside Inbox ("99+" past its cap) */
  inbox?: string;
  /* the next meeting's time, beside Calendar ("2:30 PM") */
  next?: string;
  /* Tico support's replies not read yet, on the "?" */
  support?: number;
}
export interface MenuMate {
  id: string;
  name: string;
  /* initials */
  short: string;
  hue: number;
  kind: 'person' | 'agent';
  to: string;
  live?: boolean;
  paused?: boolean;
  /** you, until the directory is read */
  blank?: boolean;
}
export interface MenuTeam {
  id: string;
  name: string;
}
/* A row of the Team tab's tree (orgTree.ts): a person or an agent, with who reports to them under it; or a team whose
   teammates have no manager, where the team sits. */
export type MenuNode =
  | {
      kind: 'mate';
      /* the actor's id */
      key: string;
      mate: MenuMate;
      /* the team this row heads: its ⋯ holds the team's Add teammate, Rules and Access */
      team?: MenuTeam;
      /* the team's name beside theirs, quiet */
      label?: string;
      kids: MenuNode[];
      /* everyone underneath */
      size: number;
    }
  | { kind: 'team'; key: string; team: MenuTeam; kids: MenuNode[]; size: number };
export interface MenuCompany {
  mark: string;
  name: string;
  needs?: boolean;
}
export interface MenuProps {
  company: MenuCompany;
  me: MenuMate;
  /* the Team tab: your direct reports, each folded, with who reports to them under them */
  org: MenuNode[];
  /* a team's ⋯ (and its right click or long press): Add teammate, Rules, Access */
  teamMenu?: (team: MenuTeam) => ReactNode;
  /* a team to show (`?team=<id>`, where old team links land): the Team tab, open down to it, its row in view */
  reveal?: string;
  counts?: MenuCounts;
  /* the pipelines, drawn under Tasks while it is open (as a section's pages are under it) */
  pipelines?: { id: string; name: string; to: string }[];
  /* whether the person may open a page: 'tasks', 'company/finance', 'library/tools', 'settings' … (default: yes) */
  can?: (page: string) => boolean;
  /* drawn as icons; inside a Frame this follows the sheet's fold */
  folded?: boolean;
  /* a note at the bottom, open menu only: the offline bar, or the new desktop app (inside the older one) */
  note?: ReactNode;
  /* The pick at the head is the company and you (concept D, Nov 23): one menu holds both. Its top half is these rows
     (this company, the others the desktop app holds, Add company) under "Companies", then the company's settings; */
  companyMenu?: ReactNode;
  /* its bottom half, under a rule: you (your row opens your own settings), then Sign out.
     With neither, the pick is a plain button that calls onPickCompany. */
  accountMenu?: ReactNode;
  onPickCompany?: () => void;
  /* On a desktop the company and you are in the title bar (J1c, shell/TitleBar): the open menu's head keeps only the "?"
     and its fold, and the folded rail has no head. A phone's menu card keeps its pick. */
  titleBar?: boolean;
  /* Opens and closes Tico support; left out (support is off on this server), the menu has no Help */
  onHelp?: () => void;
  /* Tico support's popover is open: each Help shows it, and a press closes it */
  helpOpen?: boolean;
  onMessage?: () => void;
  onCall?: () => void;
}

const ROWS: { id: MenuRowId; label: string; icon: IconName; to: string; section?: Section }[] = [
  { id: 'fleet', label: 'Home', icon: 'fleet', to: '/fleet' },
  { id: 'inbox', label: 'Inbox', icon: 'inbox', to: '/inbox' },
  { id: 'tasks', label: 'Tasks', icon: 'tasks', to: '/tasks' },
  ...SECTIONS.map((x) => ({ id: x.id, label: x.label, icon: x.icon, to: x.to, section: x })),
];
type Shown = Record<string, boolean>;
/* the row an address is under: its section, or its first part (Inbox, Tasks) */
const topOf = (path: string) => sectionOf(path)?.id ?? path.split('/')[1] ?? '';
/* the menu's paths are plain strings from the table above; the router resolves them under its base path */
const to = (path: string) => path as LinkProps['to'];
const ACTIVE = { className: 'is-active', 'aria-current': 'page' as const };

/* Whether a mate runs a turn now, read by each face itself (the root passes data's useWorking): an agent's turn
   starting or ending redraws its face alone, never the tree. Without one, a mate's own `live`. */
export const MateLive = createContext<(id: string) => boolean>(() => false);

/** When the person last wrote with each teammate, by actor id: the root reads it from their DMs, only while `on` (Team's
    Recent list shows, on the rail or in a phone's ≡). Called as a hook. */
export const MateRecent = createContext<(on: boolean) => ReadonlyMap<string, number>>(() => NO_TIMES);
const NO_TIMES: ReadonlyMap<string, number> = new Map();

/* the row or link already says the name */
function Face({ m, size }: { m: MenuMate; size: 16 | 22 }) {
  const useLive = useContext(MateLive);
  const live = useLive(m.id) || m.live;
  return <Avatar decorative kind={m.kind} name={m.name} initials={m.short} hue={m.hue} size={size} live={live} />;
}
/* a busy teammate's face, ringed, or nothing: Team's row on a phone shows these before it is opened (read by each face,
   so a turn starting or ending redraws that face alone) */
function BusyFace({ m }: { m: MenuMate }) {
  const useLive = useContext(MateLive);
  const live = useLive(m.id) || m.live;
  return live ? <Avatar decorative kind={m.kind} name={m.name} initials={m.short} hue={m.hue} size={22} live /> : null;
}
/* a folded row's hint: a person mark and how many are underneath */
function Under({ n }: { n: number }) {
  return (
    <span className="tree-n">
      <Icon name="person" />
      {n}
    </span>
  );
}
/* the rows showing, top to bottom: the folded menu's faces */
function shownMates(nodes: readonly MenuNode[], open: (key: string) => boolean): MenuMate[] {
  return nodes.flatMap(n => [...(n.kind === 'mate' ? [n.mate] : []), ...(open(n.key) ? shownMates(n.kids, open) : [])]);
}

/* a control that opens a kit menu of the given rows, or the bare control when there are none */
function dropIf(rows: ReactNode, trigger: ReactElement, side: 'top' | 'bottom' | 'right', align: 'start' | 'end') {
  if (!rows) return trigger;
  return (
    <Drop trigger={trigger} side={side} align={align}>
      {rows}
    </Drop>
  );
}

export function Menu(p: MenuProps) {
  const sheet = useSheet();
  const phone = usePhoneCards();
  const folded = p.folded ?? sheet.folded;
  const at = useLocation({ select: l => l.pathname.replace(/^\/next(?=\/|$)/, '') });
  // Needs you's views (All, Snoozed, Done) are Tasks' own: Tasks is the page there
  const path = at === '/needs-you' ? '/tasks' : at;
  const can = p.can ?? (() => true);
  const top = topOf(path);
  /* What is open here is the person's: only the menu's own controls open or shut a section or a row. Until they do,
     the section of the page the menu first drew on is open, and that first guess is kept; the Team tab shows your
     direct reports, each folded. Going deeper, or landing on a page from a link, a card or an address, never opens,
     shuts or grows anything here: the page's section is only marked. An old team link (`?team=`) is the one address
     that opens rows: the team it names. */
  const [first] = useState(path);
  const [sections, setSections] = usePref<Shown | null>('menu.sections.v1', null);
  const [rowsShown, setRowsShown] = usePref<Shown>('menu.tree.v1', {});
  const shownSections = sections ?? { [topOf(first)]: true };
  const keepSections = sections == null;
  useEffect(() => {
    if (keepSections) setSections({ [topOf(first)]: true });
  }, [keepSections, first, setSections]);
  const isOpen = (key: string) => rowsShown[key] === true;
  const flip = (key: string) => setRowsShown({ ...rowsShown, [key]: !isOpen(key) });
  // `?team=`: once the tree is read, open down to the team (on a phone, the menu card's Team section) and bring
  // its first row into view. A team named is opened once while the address names it; then its rows are the person's.
  const reveal = p.reveal ? revealTeam(p.org, p.reveal) : null;
  const revealing = reveal?.first ? p.reveal : undefined;
  const revealed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!p.reveal) revealed.current = undefined;
    if (!revealing || !reveal?.first || revealed.current === revealing) return;
    revealed.current = revealing;
    setRowsShown({ ...rowsShown, ...Object.fromEntries(reveal.open.map(k => [k, true])) });
    // on a phone the Team section of ≡ opens too, so the row is there to bring into view
    if (phone) setSections({ ...(sections ?? { [topOf(first)]: true }), 'talk:team': true });
    phone?.raise('menu');
    const row = reveal.first;
    requestAnimationFrame(() => document.querySelector(`[data-row="${CSS.escape(row)}"]`)?.scrollIntoView?.({ block: 'center' }));
  }, [p.reveal, revealing, reveal, rowsShown, setRowsShown, phone, sections, first, setSections]);
  // Team on a phone, as on the rail: the org chart, or every teammate with the ones you were last with on top
  const [sort, setSort] = usePref<TeamSort>(TEAM_SORT_PREF, 'org');
  const [seen] = usePref<Record<string, number>>(TEAM_SEEN_PREF, {});
  const useRecent = use(MateRecent);
  const recentOn = !!phone && shownSections['talk:team'] === true && sort === 'recent';
  const dms = useRecent(recentOn);
  const recent = useMemo(() => (recentOn ? recentMates(p.org, dms, seen) : []), [recentOn, p.org, dms, seen]);
  // every teammate once, in the chart's order: the busy ones' faces on a phone's closed Team row
  const everyone = useMemo(() => (phone ? recentMates(p.org, NO_TIMES, {}) : []), [phone, p.org]);
  const rows = ROWS.filter(r => can(r.id));
  const c = p.counts ?? {};
  const kidsOf = (r: (typeof ROWS)[number]): { key: string; label: string; to: string }[] => {
    if (r.id === 'tasks') return (p.pipelines ?? []).map(x => ({ key: x.id, label: x.name, to: x.to }));
    // on a phone a section's pages are its strip, over each of them; a section of one page is that page
    const pages = phone ? [] : (r.section?.pages ?? []).filter(k => can(k.id));
    return pages.length > 1 ? pages.map(k => ({ key: k.id, label: k.label, to: k.to })) : [];
  };

  const navigate = useNavigate();
  // the pick's one menu: the companies, this one's settings (a person who may open them), then you and Sign out
  const settings = can('settings') ? (
    <MenuItem
      label={`${p.company.name} settings`}
      icon="gear"
      onSelect={() => {
        // A menu command, unlike a page link, does not trigger the phone card's link handler.
        phone?.tuck();
        void navigate({ to: to('/settings') });
      }}
    />
  ) : null;
  const pickRows =
    p.companyMenu || p.accountMenu ? (
      <>
        {p.companyMenu ? <MenuGroup label="Companies">{p.companyMenu}</MenuGroup> : null}
        {settings}
        {p.accountMenu ? (
          <>
            <MenuRule />
            {p.accountMenu}
          </>
        ) : null}
      </>
    ) : null;
  // the company's mark with your face on its corner: the pick is the company and you
  const mark = (
    <>
      {p.company.mark}
      <Avatar decorative kind={p.me.kind} name={p.me.name} hue={p.me.hue} blank={p.me.blank} size={16} className="co-badge" />
    </>
  );

  if (folded) {
    const faces = shownMates(p.org, isOpen);
    return (
      <nav className="pane nav is-rail" aria-label="Main">
        {p.titleBar ? null : (
          <header className="nav-head">
            {dropIf(
              pickRows,
              <button className="co-mark" type="button" aria-label={p.company.name} title={p.company.name} onClick={pickRows ? undefined : p.onPickCompany}>
                {mark}
              </button>,
              'right',
              'start',
            )}
          </header>
        )}
        <div className="nav-scroll">
          <div className="nav-items">
            {rows.map(r => {
              const icon = (
                <span className="slot-ico">
                  <Icon name={r.icon} />
                </span>
              );
              // A section with pages under it opens the menu on that section, which shows them; the page stays. One
              // without (Calendar) is its page.
              if (kidsOf(r).length)
                return (
                  <button
                    key={r.id}
                    type="button"
                    className={top === r.id ? 'nav-item is-active' : 'nav-item'}
                    aria-current={top === r.id ? 'page' : undefined}
                    aria-label={r.label}
                    title={r.label}
                    onClick={e => {
                      // open only: a second press while it opens, or a rail the frame cannot unfold, changes nothing
                      if (!sheet.folded || !sheet.canFold) return;
                      setSections({ [r.id]: true });
                      sheet.toggleFold(e);
                      // the open menu, drawn by then, brings the section's row into view and to the focus (the icon is gone)
                      requestAnimationFrame(() => {
                        const row = document.querySelector<HTMLElement>(`nav.nav:not(.is-rail) [data-section="${r.id}"]`);
                        row?.focus({ preventScroll: true });
                        row?.scrollIntoView?.({ block: 'nearest' });
                      });
                    }}
                  >
                    {icon}
                  </button>
                );
              return (
                <Link
                  key={r.id}
                  className={at !== path && path === r.to ? 'nav-item is-active' : 'nav-item'}
                  aria-current={at !== path && path === r.to ? 'page' : undefined}
                  to={to(r.to)}
                  activeProps={ACTIVE}
                  aria-label={r.label}
                  title={r.label}
                >
                  {icon}
                </Link>
              );
            })}
          </div>
          {faces.length ? (
            <div className="tree">
              {faces.map(m => (
                <Link key={m.id} className="tree-row" to={to(m.to)} activeProps={ACTIVE} aria-label={m.name} title={m.name}>
                  <Face m={m} size={22} />
                </Link>
              ))}
            </div>
          ) : null}
        </div>
        {/* the strip's foot: Tico support and the way back open; you and Settings are in the mark's menu (on a desktop, the
            title bar) */}
        <footer className="nav-foot">
          {p.onHelp && <Help n={c.support} quiet open={p.helpOpen} onClick={p.onHelp} />}
          <IconButton icon="panel" label="Open the menu" quiet onClick={sheet.toggleFold} />
        </footer>
      </nav>
    );
  }

  const right = (id: MenuRowId, hasKids: boolean, expanded: boolean) => {
    if (id === 'calendar' && c.next) return <span className="nav-next">{c.next}</span>;
    if (id === 'inbox' && c.inbox) return <span className="nav-n">{c.inbox}</span>;
    if (hasKids)
      return (
        <span className={`nav-chev${expanded ? ' is-open' : ''}`}>
          <Icon name="chevron" />
        </span>
      );
    return null;
  };

  // the head: the company over your name, then Tico support's "?" and the fold (the foot moved up here, concept D)
  const pickButton = (
    <button
      className="co-pick"
      type="button"
      aria-haspopup="menu"
      aria-label={p.company.name ? `${p.company.name}${p.me.name ? `, ${p.me.name}` : ''}` : 'Account and company menu'}
      onClick={pickRows ? undefined : p.onPickCompany}
    >
      <span className="co-mark" aria-hidden="true">
        {mark}
      </span>
      <span className="co-two">
        <span className="co-name">{p.company.name}</span>
        <span className="co-you">{p.me.name}</span>
      </span>
      {p.company.needs ? <FlowMark /> : null}
      <Icon name="chevdown" />
    </button>
  );
  const pick = dropIf(pickRows, pickButton, 'bottom', 'start');
  const help = p.onHelp && <Help n={c.support} open={p.helpOpen} onClick={p.onHelp} />;
  const itemsOf = (list: typeof rows, after?: Partial<Record<MenuRowId, ReactNode>>) => (
    <div className="nav-items">
      {list.map(r => {
        const kids = kidsOf(r);
        const board = phone && r.id === 'tasks' ? { search: { view: 'board' } as never } : undefined;
        const hasKids = kids.length > 0;
        const canToggle = hasKids && top === r.id && !!r.section;
        const expanded = hasKids && shownSections[r.id] === true;
        // shut, the section marks the page inside it, which changes nothing else; on a phone a section marks each of its
        // pages (Alignment its Rules, Library its Files…)
        const inside = !!phone && !!r.section && path !== r.to && top === r.id;
        const here = path === r.to || (!expanded && top === r.id) || inside;
        const content = (
          <>
            <Icon name={r.icon} className={r.id === 'inbox' && c.inbox ? 'is-ask' : undefined} />
            <span className="nav-label">{r.label}</span>
            {right(r.id, hasKids, expanded)}
          </>
        );
        return [
          canToggle ? (
            <button
              key={r.id}
              type="button"
              data-section={r.id}
              className={here ? 'nav-item is-active' : 'nav-item'}
              aria-current={here ? 'page' : undefined}
              aria-expanded={expanded}
              onClick={() => setSections({ ...shownSections, [r.id]: !expanded })}
            >
              {content}
            </button>
          ) : (
            // choosing a section here opens it, and shuts the others; it is lit on its own pages alone (Company is not
            // lit on Automations' /company/routines)
            <Link
              key={r.id}
              data-section={r.id}
              className={here ? 'nav-item is-active' : 'nav-item'}
              aria-current={here ? 'page' : undefined}
              to={to(r.to)}
              {...board}
              // the router marks a link to an address the page is under too; only its own address is it
              activeOptions={{ exact: true }}
              onClick={() => setSections({ [r.id]: true })}
            >
              {content}
            </Link>
          ),
          expanded ? (
            <div key={`${r.id}-kids`} className="nav-kids" data-pipelines={board ? '' : undefined}>
              {kids.map(k => (
                <Link key={k.key} className="nav-kid" to={to(k.to)} {...board} activeProps={ACTIVE} activeOptions={{ includeSearch: !board, exact: kids.some(o => o !== k && o.to.startsWith(`${k.to}/`)) }}>
                  {board ? <span className="nav-label">{k.label}</span> : k.label}
                  {board && path === k.to && <Icon name="check" />}
                </Link>
              ))}
            </div>
          ) : null,
          after?.[r.id] ?? null,
        ];
      })}
    </div>
  );
  const items = itemsOf(rows);
  const tabs = (
    <div className="cat">
      <b className="cat-title">Team</b>
      <span className="acts">
        <IconButton icon="message" label="Message" size="sm" quiet onClick={p.onMessage} />
        <IconButton icon="call" label="Call" size="sm" quiet onClick={p.onCall} />
      </span>
    </div>
  );
  /* Team: one tree by reporting line, from your direct reports down (orgTree.ts). A name opens your DM with them; the
     chevron (with the count of everyone underneath while folded) opens or folds their reports. A team that has no
     row of its own to sit on is a row that opens and folds wherever it is pressed. A row that heads a team carries
     the team's Add teammate, Rules and Access on its ⋯, a right click or a long press. */
  const row = (n: MenuNode): ReactNode => {
    const open = n.kids.length > 0 && isOpen(n.key);
    // the team the address names: the rows that stand for it are lit
    const hl = !!p.reveal && n.team?.id === p.reveal;
    const own = n.team && p.teamMenu ? p.teamMenu(n.team) : null;
    // on a person's or an agent's row, the menu says whose team it acts on
    const items =
      own && n.kind === 'mate' ? (
        <>
          <div className="menu-team">
            <Icon name="people" />
            <span>{n.team!.name}</span>
          </div>
          {own}
        </>
      ) : (
        own
      );
    const withMenu = (el: ReactElement) => (items ? <ContextMenu items={items}>{el}</ContextMenu> : el);
    const more = items ? (
      <Drop trigger={<IconButton icon="more" label={`More for ${n.team!.name}`} size="sm" quiet className="tree-more" />} side="bottom" align="end">
        {items}
      </Drop>
    ) : null;
    const under = n.kids.length && !open ? <Under n={n.size} /> : null;
    const line =
      n.kind === 'team' ? (
        <div className={`tree-line${hl ? ' is-hl' : ''}`} data-row={n.key}>
          {withMenu(
            <button type="button" className={`tree-team${open ? ' is-open' : ''}`} aria-expanded={open} onClick={() => flip(n.key)}>
              <span className="tree-ic">
                <Icon name="people" />
              </span>
              <span className="tree-name">{n.team.name}</span>
              {under}
              <span className="tree-chev">
                <Icon name="chevron" />
              </span>
            </button>,
          )}
          {more}
        </div>
      ) : (
        <div className={`tree-line${hl ? ' is-hl' : ''}`} data-row={n.key}>
          {withMenu(
            <Link className="tree-row" to={to(n.mate.to)} activeProps={ACTIVE} title={n.mate.name}>
              <Face m={n.mate} size={22} />
              <span className="tree-name">{n.mate.name}</span>
              {n.label ? <span className="tree-label">{n.label}</span> : null}
              {n.mate.paused && <span className="pill pill-flag">Paused</span>}
            </Link>,
          )}
          {more}
          {n.kids.length ? (
            <button
              type="button"
              className={`tree-fold${open ? ' is-open' : ''}`}
              aria-expanded={open}
              aria-label={open ? `Fold ${n.mate.name}'s reports` : `${n.size} under ${n.mate.name}`}
              title={open ? undefined : `${n.size} under ${n.mate.name}`}
              onClick={() => flip(n.key)}
            >
              {under}
              <span className="tree-chev">
                <Icon name="chevron" />
              </span>
            </button>
          ) : null}
        </div>
      );
    return (
      <div key={n.key} className="tree-node">
        {line}
        {open ? <div className="org">{n.kids.map(row)}</div> : null}
      </div>
    );
  };
  const tree = (
    <section className="ca" aria-label="Team">
      {tabs}
      <div className="ca-list tree-org">{p.org.map(row)}</div>
    </section>
  );
  /* On the phone the menu is ≡'s sheet, as the desk's rail: Inbox (with what waits in it), Tasks and the sections (a
     section's pages are its strip over each of them), then Team, opening in place with Org | Recent, Message and Call, then Help, and
     at the foot the pick: the companies, this one's settings, you. PhoneCards puts Search over it, and Back
     to page while a card is up. */
  if (phone) {
    const talkOpen = (id: string) => shownSections[`talk:${id}`] === true;
    const talk = (id: string, label: string, icon: IconName, body: ReactNode, shut?: ReactNode) => {
      const open = talkOpen(id);
      return (
        <>
          <button type="button" className="nav-item" aria-expanded={open} onClick={() => setSections({ ...shownSections, [`talk:${id}`]: !open })}>
            <Icon name={icon} />
            <span className="nav-label">{label}</span>
            {open ? null : shut}
            <span className={`nav-chev${open ? ' is-open' : ''}`}>
              <Icon name="chevron" />
            </span>
          </button>
          {open ? <div className="nav-kids m-talk">{body}</div> : null}
        </>
      );
    };
    const foot = dropIf(pickRows, pickButton, 'top', 'start');
    return (
      <>
        <nav className="m-scroll" aria-label="Main">
          {itemsOf(rows)}
          <div className="nav-items">
            {talk(
              'team',
              'Team',
              'people',
              <>
                <div className="m-acts">
                  <div className="desk-tm-sort" role="group" aria-label="Order the team">
                    {(['org', 'recent'] as const).map(s => (
                      <button key={s} type="button" aria-pressed={sort === s} onClick={() => setSort(s)}>
                        {s === 'org' ? 'Org' : 'Recent'}
                      </button>
                    ))}
                  </div>
                  <IconButton icon="message" label="Message" size="sm" quiet onClick={p.onMessage} />
                  <IconButton icon="call" label="Call" size="sm" quiet onClick={p.onCall} />
                </div>
                <div className="tree-org">
                  {sort === 'org'
                    ? p.org.map(row)
                    : recent.map(m => (
                        <div key={m.id} className="tree-line" data-row={m.id}>
                          <Link className="tree-row" to={to(m.to)} activeProps={ACTIVE} title={m.name}>
                            <Face m={m} size={22} />
                            <span className="tree-name">{m.name}</span>
                            {m.paused && <span className="pill pill-flag">Paused</span>}
                          </Link>
                        </div>
                      ))}
                </div>
              </>,
              // closed, the faces of who is busy now (a few at most, CSS)
              <span className="m-busy" aria-hidden="true">
                {everyone.map(m => (
                  <BusyFace key={m.id} m={m} />
                ))}
              </span>,
            )}
            {p.onHelp && (
              <>
                <hr className="m-rule" />
                <button type="button" className={p.helpOpen ? 'nav-item is-active' : 'nav-item'} aria-expanded={!!p.helpOpen} onClick={p.onHelp}>
                  <Icon name="help" />
                  <span className="nav-label">Help</span>
                  {c.support ? <span className="nav-pill">{c.support}</span> : null}
                </button>
              </>
            )}
          </div>
        </nav>
        <footer className="m-foot">{foot}</footer>
        {p.note}
      </>
    );
  }

  return (
    <nav className="pane nav" aria-label="Main">
      <header className="nav-head">
        {p.titleBar ? null : pick}
        <span className="grow" />
        {help}
        {sheet.canFold ? <IconButton icon="panel" label="Fold the menu" quiet onClick={sheet.toggleFold} /> : null}
      </header>
      <div className="nav-scroll">
        {items}
        {tree}
      </div>
      {p.note}
    </nav>
  );
}

/* The head's "?": Tico support, with a count of its unread replies (the menu's grey count). */
function Help({ n, quiet, open = false, onClick }: { n?: number; quiet?: boolean; open?: boolean; onClick?: () => void }) {
  const label = n ? `Tico support, ${n} unread` : 'Tico support';
  return (
    <span className="slot-ico help-slot">
      <IconButton icon="help" label={label} quiet={quiet} className={open ? 'is-on' : undefined} aria-expanded={open} onClick={onClick} />
      {n ? (
        <i className="slot-n" aria-hidden="true">
          {n}
        </i>
      ) : null}
    </span>
  );
}
