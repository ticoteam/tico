import { useMemo, useState, type CSSProperties, type ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { filtered, forest, labels, type Branch, type Health, type Objective, type Person } from './model';
import type { FleetSearch } from './routing';
import './fleet.css';

const savedFolds: Record<'org' | 'goals', Set<string>> = { org: new Set(), goals: new Set() };

function readFleetFolds(mode: 'org' | 'goals'): Set<string> {
  return new Set(savedFolds[mode]);
}

function writeFleetFolds(mode: 'org' | 'goals', next: Set<string>): void {
  savedFolds[mode] = new Set(next);
}

function clearFleetFolds(mode: 'org' | 'goals'): void {
  savedFolds[mode].clear();
}

export function resetFleetFolds() {
  savedFolds.org.clear();
  savedFolds.goals.clear();
}

type Controls = {
  people: Person[];
  viewer?: string;
  goals: Objective[];
  chat: (a: Person) => string;
  addBot?: () => void;
  addGoal?: () => void;
  assign?: (a: Person) => void;
  plan: (a: Person) => ReactNode;
  mobile?: {
    message: (a: Person, peers: string[]) => void;
    goal: (a: Person) => void;
    allowed: Set<string>;
  };
  detail: (g: Objective, close: () => void) => ReactNode;
  notice?: ReactNode;
  search: FleetSearch;
  onSearchChange: (patch: Partial<FleetSearch>, opts?: { push?: boolean }) => void;
};

export function Face({ a }: { a: Person }) {
  const hash = [...a.name].reduce((n, c) => (31 * n + c.charCodeAt(0)) >>> 0, 0);
  const i = a.portrait ?? (a.human ? hash % 4 : 4 + (hash % 12));
  const initials = a.name
    .split(/[\s-]+/)
    .slice(0, 2)
    .map((s) => s.charAt(0))
    .join('')
    .toUpperCase();
  return (
    <span
      className={'mc-face av ' + (a.human ? 'is-person human' : 'is-agent') + (a.working ? ' is-live' : '')}
      aria-hidden="true"
      style={
        {
          '--h': hash % 360,
          '--px': ((i % 4) * 100) / 3 + '%',
          '--py': (Math.floor(i / 4) * 100) / 3 + '%',
          '--cat': i % 2 ? '99%' : '1%',
          '--cat-y': i % 2 ? '63%' : '18%',
        } as CSSProperties
      }
    >
      <span>{initials}</span>
    </span>
  );
}

export function Mark({ status }: { status: Health }) {
  return <i className="mc-mark" data-health={status} title={labels[status]} aria-label={labels[status]} role="img" />;
}

function owner(n: Branch) {
  return n.objectives[0]?.owner === 'company' ? 'Company' : n.objectives[0]?.ownerName || 'Owner unavailable';
}

function Match({ item, active, click, children }: { item: string; active: boolean; click: () => void; children: ReactNode }) {
  return (
    <button aria-label={item} aria-pressed={active} onClick={click}>
      {children}
    </button>
  );
}

function ancestors(node?: Branch): Branch[] {
  const path: Branch[] = [];
  for (let p = node; p; p = p.parent) path.unshift(p);
  return path;
}

export function Board({ people, viewer, goals, chat, mobile, addBot, addGoal, plan, detail, assign, notice, search: url, onSearchChange }: Controls) {
  const byGoal = url.by === 'goals';
  const graph = url.view !== 'table';
  const attention = url.status === 'at_risk';
  const focus = url.focus ?? (url.scope === 'all' ? '' : undefined);
  const externalQ = url.q ?? '';
  const [q, setLocalQ] = useState(externalQ);
  const [seenQ, setSeenQ] = useState(externalQ);
  const [sentQ, setSentQ] = useState<string[]>([]);
  if (seenQ !== externalQ) {
    setSeenQ(externalQ);
    const at = sentQ.indexOf(externalQ);
    if (at >= 0) {
      setSentQ(sentQ.slice(at + 1));
    } else {
      if (sentQ.length) setSentQ([]);
      setLocalQ(externalQ);
    }
  }
  const [goal, open] = useState<Objective>();
  const mode: 'org' | 'goals' = byGoal ? 'goals' : 'org';
  const [folds, setFolds] = useState<Set<string>>(() => readFleetFolds(mode));
  const [seenMode, setSeenMode] = useState(mode);
  if (seenMode !== mode) {
    setSeenMode(mode);
    setFolds(readFleetFolds(mode));
  }
  const tree = useMemo(() => forest(people, goals, byGoal), [people, goals, byGoal]);
  const roots = useMemo(() => filtered(tree.roots, q, attention, graph), [tree, q, attention, graph]);
  const filtering = !!q.trim() || attention;
  const me = !byGoal && viewer ? tree.nodes.get(viewer) : undefined;
  const openBranch = me && me.children.length ? ancestors(me) : [];
  const first = openBranch[0];
  const ordered = !filtering && first ? [first, ...roots.filter((n) => n !== first)] : roots;
  const company = byGoal ? roots.filter((n) => n.objectives[0]?.owner === 'company') : [];
  const start = openBranch.at(-1) ?? (company.length === 1 && company[0]?.children.length ? company[0] : roots.length === 1 ? roots[0] : undefined);
  const root = filtering || focus === '' ? undefined : focus ? tree.nodes.get(focus) : start;
  const layer = root ? root.children : roots;
  const path = ancestors(root?.parent);
  const add = byGoal ? addGoal : addBot;
  function setGraph(next: boolean) {
    if (next === graph) return;
    onSearchChange({ view: next ? undefined : 'table' });
  }
  function setAttention(next: boolean) {
    if (next === attention) return;
    onSearchChange({ status: next ? 'at_risk' : undefined });
  }
  function search(next: string) {
    setLocalQ(next);
    const normalized = next.trim() ? next.slice(0, 120) : '';
    if (normalized === externalQ && !sentQ.length) return;
    if (sentQ.at(-1) === normalized) return;
    setSentQ((prev) => [...prev, normalized]);
    onSearchChange({ q: normalized || undefined });
  }
  function zoom(next: string | undefined) {
    const resolved = next && start && next === start.id ? undefined : next;
    if (resolved === focus) return;
    onSearchChange(
      resolved === '' ? { focus: undefined, scope: 'all' } : { focus: resolved, scope: undefined },
      { push: true },
    );
  }
  function explore(id: string) {
    setLocalQ('');
    if (externalQ !== '' || sentQ.length) setSentQ((prev) => [...prev, '']);
    onSearchChange({ focus: id, scope: undefined, q: undefined, status: undefined }, { push: true });
  }
  function group(next: boolean) {
    if (next === byGoal) return;
    const nextMode: 'org' | 'goals' = next ? 'goals' : 'org';
    clearFleetFolds(nextMode);
    setFolds(new Set());
    onSearchChange({ by: next ? 'goals' : undefined, focus: undefined, scope: undefined });
  }
  function toggle(id: string) {
    const next = new Set(folds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    writeFleetFolds(mode, next);
    setFolds(next);
  }
  function expandedRow(n: Branch, depth: number) {
    const startOpen = openBranch.length ? openBranch.includes(n) : depth === 0;
    return filtering || startOpen !== folds.has(n.id);
  }
  function message(a: Person) {
    if (!mobile || a.id === viewer) return;
    const peers = new Set<string>();
    function include(n: Branch, depth: number) {
      if (n.person && n.person.id !== viewer) peers.add(n.person.id);
      if (!graph && expandedRow(n, depth)) n.children.forEach((c) => include(c, depth + 1));
    }
    if (graph && root) include(root, 0);
    (graph ? layer : ordered).forEach((n) => include(n, 0));
    mobile.message(a, [...peers]);
  }
  function who(n: Branch) {
    const a = n.person;
    if (!a)
      return (
        <span className="mc-person">
          <Icon name="people" />
          {owner(n)}
        </span>
      );
    const identity = (
      <>
        <Face a={a} />
        <span className="mc-copy">
          <b>{a.name}</b>
          {!byGoal && a.team && <small>{a.team}</small>}
        </span>
      </>
    );
    if (mobile) {
      if (a.id === viewer) return <span className="mc-person">{identity}</span>;
      return (
        <button className="mc-person" aria-label={'Chat with ' + a.name} onClick={() => message(a)}>
          {identity}
        </button>
      );
    }
    return (
      <Link href={chat(a)} className="mc-person" aria-label={'Chat with ' + a.name} title={'Chat with ' + a.name}>
        {identity}
      </Link>
    );
  }
  function shortcuts(a: Person) {
    if (!mobile) return null;
    const file = plan(a);
    const canAdd = mobile.allowed.has(a.id);
    const canChat = !!viewer && a.id !== viewer;
    if (!file && !canAdd && !canChat) return null;
    return (
      <div className="mc-shortcuts">
        {canChat && (
          <button aria-label={'Message ' + a.name} title={'Chat with ' + a.name} onClick={() => message(a)}>
            <Icon name="sms" />
          </button>
        )}
        {file}
        {canAdd && (
          <button aria-label={'Add goal for ' + a.name} title={'Add goal for ' + a.name} onClick={() => mobile.goal(a)}>
            <Icon name="target" />
          </button>
        )}
      </div>
    );
  }
  function summary(n: Branch) {
    return n.objectives.length ? (
      n.objectives.map((g) => (
        <button key={g.id} className="mc-objective" onClick={() => open(g)} title={g.title}>
          <Mark status={g.status} />
          <span>{g.title}</span>
        </button>
      ))
    ) : n.person && mobile?.allowed.has(n.person.id) ? null : (
      <span className="mc-no">No goals</span>
    );
  }
  function dots(n: Branch) {
    if (!n.children.length) return null;
    return (
      <span className="mc-reports">
        {n.children.map((c) => {
          const title = c.title + ' · ' + (c.objectives.length ? labels[c.status] : 'No goals');
          const person = c.person;
          if (!byGoal && person && mobile) {
            const mark = c.objectives.length ? <Mark status={c.status} /> : <i className="mc-mark is-empty" role="img" aria-label="No goals" />;
            return person.id === viewer ? (
              <span key={c.id} title={title}>
                {mark}
              </span>
            ) : (
              <button key={c.id} title={title} aria-label={'Chat with ' + c.title} onClick={() => message(person)}>
                {mark}
              </button>
            );
          }
          return !byGoal && c.person ? (
            <Link key={c.id} href={chat(c.person)} title={title} aria-label={'Chat with ' + c.title}>
              {c.objectives.length ? <Mark status={c.status} /> : <i className="mc-mark is-empty" role="img" aria-label="No goals" />}
            </Link>
          ) : (
            <button key={c.id} title={title} aria-label={title} onClick={() => open(c.objectives[0])}>
              <Mark status={c.status} />
            </button>
          );
        })}
      </span>
    );
  }
  function row(n: Branch, depth: number): ReactNode {
    const a = n.person;
    const expanded = expandedRow(n, depth);
    const update = byGoal ? (n.objectives[0]?.note ?? a?.update) : a?.update;
    const count = n.children.length;
    return (
      <div key={n.id}>
        <div className="mc-tr" style={{ '--level': Math.min(depth, 5) } as CSSProperties}>
          <div className="mc-name">
            {count > 0 ? (
              <button
                className="mc-square mc-fold"
                aria-expanded={expanded}
                disabled={filtering}
                aria-label={(expanded ? 'Collapse ' : 'Expand ') + n.title}
                onClick={() => toggle(n.id)}
              >
                <Icon name="chevron" />
              </button>
            ) : (
              <span className="mc-indent" />
            )}
            {byGoal ? <div className="mc-goals">{summary(n)}</div> : who(n)}
          </div>
          <div className="mc-contributors">
            {count > 0 && (
              <>
                <span>{count}</span>
                {dots(n)}
              </>
            )}
          </div>
          <div className="mc-goals">{byGoal ? who(n) : summary(n)}</div>
          <div className="mc-update" title={update}>
            {update || '—'}
          </div>
          <div className="mc-tools">
            {a && !mobile && plan(a)}
            {a && assign && !a.human && (
              <button className="mc-square" title="Assign task" aria-label={'Assign task to ' + a.name} onClick={() => assign(a)}>
                <Icon name="plus" />
              </button>
            )}
            {a && !mobile && (
              <Link className="mc-square" href={chat(a)} aria-label={'Message ' + a.name} title={'Message ' + a.name}>
                <Icon name="message" />
              </Link>
            )}
          </div>
          {a && shortcuts(a)}
        </div>
        {expanded && n.children.map((c) => row(c, depth + 1))}
      </div>
    );
  }
  function card(n: Branch, main = false) {
    const size = n.children.length;
    return (
      <article className={'mc-card' + (main ? ' mc-primary' : '')} key={n.id} data-testid={main ? 'home-focus' : undefined}>
        {byGoal ? (
          <>
            {summary(n)}
            {who(n)}
          </>
        ) : (
          <>
            {who(n)}
            <div className="mc-goals">{summary(n)}</div>
          </>
        )}
        {size > 0 && (
          <div className="mc-card-bottom">
            <button
              className="mc-more"
              onClick={() => explore(n.id)}
              disabled={main}
              aria-label={'Explore ' + n.title}
            >
              {size} {byGoal ? (size === 1 ? 'subgoal' : 'subgoals') : size === 1 ? 'report' : 'reports'}
              {!main && <Icon name="chevron" />}
            </button>
            {dots(n)}
          </div>
        )}
        {!size && !byGoal && n.person?.update && <p>{n.person.update}</p>}
        {n.person && shortcuts(n.person)}
      </article>
    );
  }
  return (
    <main className="pane page mc" aria-label="Home" data-target="page:/fleet">
      <header className="mc-head">
        <div className="mc-controls">
          <h1>Home</h1>
          <button className="mc-add" onClick={add} disabled={!add}>
            <Icon name="plus" />
            {byGoal ? 'Add goal' : 'Add bot'}
          </button>
        </div>
        <div className="mc-controls mc-filters">
          <div className="mc-seg" role="group" aria-label="Group by">
            <Match item="Org" active={!byGoal} click={() => group(false)}>
              <Icon name="org" />
              Org
            </Match>
            <Match item="Goals" active={byGoal} click={() => group(true)}>
              <Icon name="target" />
              Goals
            </Match>
          </div>
          <div className="mc-seg" role="group" aria-label="Layout">
            <Match item="Table" active={!graph} click={() => setGraph(false)}>
              <Icon name="list" />
              Table
            </Match>
            <Match item="Graph" active={graph} click={() => setGraph(true)}>
              <Icon name="graph" />
              Graph
            </Match>
          </div>
          <div className="mc-space" />
          <button className="mc-warn" aria-label="At risk" aria-pressed={attention} onClick={() => setAttention(!attention)}>
            <Mark status="yellow" />
            <Mark status="red" />
            At risk
          </button>
          <label className="mc-search">
            <Icon name="search" />
            <input
              type="search"
              aria-label="Search"
              placeholder={byGoal ? 'Find goals or owners' : 'Find people or bots'}
              value={q}
              onChange={(e) => search(e.target.value)}
            />
          </label>
        </div>
      </header>
      {notice}
      {graph ? (
        <div className="mc-graph" key={root?.id ?? 'roots'} data-scroll-restoration-id="mission-graph">
          <div className="mc-breadcrumb">
            {root && (root.parent || roots.length > 1) && <button onClick={() => zoom('')}>All {byGoal ? 'goals' : 'people'}</button>}
            {path.map((a) => (
              <button key={a.id} onClick={() => zoom(a.id)}>
                <Icon name="chevron" />
                {a.title}
              </button>
            ))}
          </div>
          {roots.length > 0 && (
            <div className="mc-tree-top">
              {root ? card(root, true) : <div className="mc-tree-title">{filtering ? 'Matches' : byGoal ? 'Goals' : 'Organization'}</div>}
            </div>
          )}
          {!!layer.length && (
            <div className="mc-branches" data-flat={filtering || undefined}>
              {layer.map((n) => card(n))}
            </div>
          )}
        </div>
      ) : (
        <div className="mc-table" key={byGoal ? 'goals' : 'org'} data-scroll-restoration-id="mission-table">
          <div className="mc-band" aria-hidden="true" />
          <div className="mc-th">
            <span>{byGoal ? 'Goal' : 'Teammate'}</span>
            <span>{byGoal ? 'Subgoals' : 'Direct reports'}</span>
            <span>{byGoal ? 'Owner' : 'Goals'}</span>
            <span>Latest update</span>
            <span />
          </div>
          {ordered.map((n) => row(n, 0))}
        </div>
      )}
      {!roots.length && <div className="mc-empty">{filtering ? 'No matches' : byGoal ? 'No goals yet' : 'No teammates yet'}</div>}
      {goal && detail(goal, () => open(undefined))}
    </main>
  );
}
