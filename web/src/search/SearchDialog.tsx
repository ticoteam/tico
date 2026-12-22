import { Dialog } from '@base-ui/react/dialog';
import { useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type RefObject } from 'react';
import { allLoaded, ctxFor, loadAllActions, registry, run, type AnyAction } from '@/actions';
import { Avatar } from '@/kit/Avatar';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { onBack, useCards } from '@/kit/Popover';
import { Skeleton } from '@/kit/Skeleton';
import { useTopLayer } from '@/kit/Toast';
import { Dot } from '@/tico/dot';
import { columnsNow, GO_TO, isSubPage, MAX_COLS, moveIn, resultColumns, type Column } from './columns';
import * as copy from './copy';
import { loaded, loadProviders, providers, type Lead, type SearchHit, type SearchProvider } from './providers';
import { bestFirst, gather, highlight, isExact, isViewHit, pillsOf, remember, runKey, sharedTitles, shownTitle, showsAside, steady, type Group } from './results';
import './search.css';
import { caught, clearSearchOpener, closeSearch, released, searchOpener, useSearchState } from './state';

/* The palette from pages/8-settings/more.html?screen=search: it drops from the menu's head and covers the menu and the
   page, which dim; Tico stays lit, since the Ask Tico button in the foot hands the words to it. Base UI's dialog
   directly, not kit's: that one is a titled modal with a foot of buttons over a scrim that would dim Tico too. */
export function SearchDialog() {
  const { open, q, n, grow } = useSearchState();
  // over a task open over the page, in its layer: the task's dialog hides all outside it from a screen reader
  const over = useTopLayer();
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => !next && closeSearch()}
      onOpenChangeComplete={(now) => !now && clearSearchOpener()}
    >
      <Dialog.Portal container={over ?? undefined}>
        {/* clear, over the whole app: a click anywhere off the palette closes it. Base UI closes a modal only on a press
            that lands on its backdrop, and its own unstyled one sits under the shell, which takes every click. */}
        <Dialog.Backdrop className="pal-off" />
        {/* keyed by each open, so the field starts again from what it was opened with */}
        <Palette key={n} n={n} opened={q} grow={!!grow} />
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** Where it drops: on a computer with the title bar (J1c), centred just under the title bar's search; else from the
    visible menu sheet's top edge. */
function dropAt(): { style: CSSProperties; under: boolean } {
  const bar = document.documentElement.dataset.layout === 'cards' ? null : document.querySelector('.shell-title .shell-search');
  const s = bar?.getBoundingClientRect();
  if (s?.width) {
    const style = { top: Math.round(s.bottom + GAP_UNDER), '--pal-cx': `${Math.round(s.left + s.width / 2)}px` } as CSSProperties;
    return { style, under: true };
  }
  const r = document.querySelector('.shell-frame .nav')?.getBoundingClientRect();
  return { style: r?.width ? { left: Math.round(r.left), top: Math.round(r.top) } : {}, under: false };
}
/** The room between the title bar's search and the palette under it. */
const GAP_UNDER = 6;

/** On a phone the keyboard covers the page's bottom (iOS shrinks only the visual viewport, and may pan it): the
    palette keeps inside what can be seen. */
function useVisible(el: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const vv = window.visualViewport;
    const node = el.current;
    if (!vv || !node) return;
    const put = () => {
      node.style.setProperty('--vv-h', `${Math.round(vv.height)}px`);
      node.style.setProperty('--vv-top', `${Math.max(0, Math.round(vv.offsetTop))}px`);
    };
    put();
    vv.addEventListener('resize', put);
    vv.addEventListener('scroll', put);
    return () => {
      vv.removeEventListener('resize', put);
      vv.removeEventListener('scroll', put);
    };
  }, [el]);
}

/** What this open's field holds, kept outside it: the layer closing under the palette (Back closes the task) draws it
    again in another. */
const draft = { n: -1, q: '' };

function Palette({ n, opened, grow }: { n: number; opened: string; grow: boolean }) {
  // anything typed between the tap (or Cmd+K) and this field drawing went to the catcher (state.ts)
  const [q, setQ] = useState(() => (draft.n === n ? draft.q : opened + caught()));
  useEffect(() => {
    draft.n = n;
    draft.q = q;
  }, [n, q]);
  // what came back, for which words and from which providers: an answer from before the features' providers were in is
  // shown while theirs comes, never taken as the whole answer
  const [results, setResults] = useState<{
    query: string;
    from: readonly SearchProvider[] | null;
    actions: ReadonlyMap<string, AnyAction> | null;
    groups: Group[];
    drawn: Group[];
    done: boolean;
  }>({
    query: opened,
    from: null,
    actions: null,
    groups: [],
    drawn: [],
    done: false,
  });
  // the pointer has moved over the palette, or the arrows over its rows, since the words changed: a slower kind that
  // answers now goes after what is on screen (results.ts steady), so no row moves away from under them
  const held = useRef(false);
  const onScreen = useRef<Group[]>([]);
  // the row the pointer or the arrows are on; only one the arrows moved to is Enter's
  const [selected, setSelected] = useState<{ key: string; keys: boolean }>();
  // the pill picked; none is All
  const [picked, setPicked] = useState<string>();
  // Enter pressed while the results for these words were still on their way: it acts once they are in
  const waiting = useRef<string>(undefined);
  const [drop, setDrop] = useState(dropAt);
  // the window narrowed to the phone's cards while open: the one list from the top again
  const cards = useCards();
  const under = drop.under && !cards;
  // the window resized, or moved between the phone's cards and the sheets: measured again where the search is now
  useEffect(() => {
    let frame = 0;
    const again = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const next = dropAt();
        setDrop((had) => (had.under === next.under && JSON.stringify(had.style) === JSON.stringify(next.style) ? had : next));
      });
    };
    again();
    window.addEventListener('resize', again);
    return () => {
      window.removeEventListener('resize', again);
      cancelAnimationFrame(frame);
    };
  }, [cards]);
  const [restore] = useState(searchOpener);
  const field = useRef<HTMLInputElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const acted = useRef(false);
  useVisible(popup);
  // Back on a phone puts it away (it draws only while it is open)
  useEffect(() => onBack(closeSearch), []);

  // the cursor moves from the catcher to the field as it draws, so the keyboard a tap raised stays up
  useLayoutEffect(() => {
    const f = field.current;
    if (!f) return;
    f.focus({ preventScroll: true });
    f.setSelectionRange(f.value.length, f.value.length);
    released();
  }, []);

  useEffect(() => {
    const app = document.querySelector('.shell-frame');
    app?.classList.add('is-search');
    return () => app?.classList.remove('is-search');
  }, []);

  // People and pages answer at once; the features' providers and every area's actions load on the first open and are
  // kept after. Until they are in, the results are still on their way: Tasks shows its bars and an Enter waits, never
  // adding a task early.
  const [from, setFrom] = useState(() => providers);
  const [ready, setReady] = useState(() => loaded);
  const [actions, setActions] = useState(allLoaded);
  useEffect(() => {
    let live = true;
    void loadProviders().then((all) => {
      if (!live) return;
      setFrom(all);
      setReady(true);
    });
    void loadAllActions().then((all) => live && setActions(all));
    return () => {
      live = false;
    };
  }, []);

  useEffect(() => {
    const stop = new AbortController();
    const show = (g: Group[], done: boolean) => {
      if (stop.signal.aborted) return;
      setResults({ query: q, from, actions, groups: g, drawn: steady(held.current ? onScreen.current : [], g), done });
    };
    void gather(q, from, (actions ?? registry).values(), ctxFor('search'), stop.signal, (g) => show(g, false)).then((g) => show(g, true));
    return () => stop.abort();
  }, [q, from, actions]);

  const words = q.trim();
  // under the title bar with nothing typed: Recent, Go to and Team side by side (columns.ts), read when the field empties
  const blank = !words;
  const cols = useMemo(() => (under && blank ? columnsNow() : null), [under, blank]);
  const groups = results.query === q ? results.groups : [];
  const drawn = results.query === q ? results.drawn : [];
  useLayoutEffect(() => {
    onScreen.current = drawn;
  });
  const loading = !ready || !actions || results.query !== q || results.from !== from || results.actions !== actions || !results.done;
  const ask = words && actions?.has('tico.ask') ? words : '';

  // Words typed: All, then one pill a kind. All is the kinds that found something side by side on a computer
  // (resultColumns), in a palette as wide for one kind as for three, so none shifts as the next arrives; and every hit
  // best first with its kind on a phone. A pill picked is that kind alone. Nothing typed: Recent views and Recent, by
  // their names.
  const pills = words ? pillsOf(drawn) : [];
  const pill = pills.find((p) => p.group === picked);
  const best = words && !pill ? bestFirst(groups, q) : [];
  const shown: Column[] | null = words ? (under && !pill ? resultColumns(drawn) : null) : cols?.length ? cols.map((g) => ({ ...g, parts: [g] })) : null;
  const columned = !!shown;
  const lists: { name: string; hits: SearchHit[] }[] = shown ?? (words ? [{ name: pill?.label ?? copy.all, hits: pill ? pill.hits : best.map((b) => b.hit) }] : groups);
  // a row's kind, said on it in the one best-first list
  const tags = pill || columned ? null : new Map(best.map((b) => [b.hit, b.tag]));
  // Enter and the arrows move over these alone: the foot's buttons are buttons of their own, so words typed into the
  // field never reach Tico, and never add a task from there, unless one is pressed
  const hits = lists.flatMap((g) => g.hits);
  // a row's id for the arrows and Enter: the same thing can be in two columns (a teammate in Recent and in Team)
  // (by its own kind, not the column's name: that changes as another kind joins the stack)
  const ids = shown ? shown.flatMap((c) => c.parts.flatMap((p) => p.hits.map((h) => `${p.name}:${h.key}`))) : hits.map((h) => h.key);
  const count = hits.length;
  const starts = lists.map((_, g) => lists.slice(0, g).reduce((sum, x) => sum + x.hits.length, 0));
  const shared = sharedTitles(hits, q);
  // the best answer to the words: the pill's first row, or the first of every hit best first
  const top = pill ? pill.hits[0] : best[0]?.hit;
  // what Enter does with nothing picked by the arrows: open an exact match, else add a task with these words
  const opens = !!words && !!top && isExact(top, q);
  // the row lit: the one the pointer or the arrows are on, else the exact match Enter opens, else none
  const at = selected ? ids.indexOf(selected.key) : -1;
  const on = at >= 0 ? at : opens ? hits.findIndex((h) => runKey(h) === runKey(top!)) : -1;

  const changeQuery = (value: string) => {
    setQ(value);
    setSelected(undefined);
    held.current = false;
    waiting.current = undefined;
  };
  const select = (i: number, keys: boolean) => {
    const key = ids[i];
    held.current = true;
    setSelected(key ? { key, keys } : undefined);
  };
  const choose = (hit: SearchHit | undefined) => {
    if (!hit) return;
    acted.current = true;
    closeSearch();
    // a Recent views row is that list's own, not Search's
    if (!isViewHit(hit)) remember(hit);
    void run(hit.run.id, hit.run.input, { via: 'search' });
  };
  const addTask = () => {
    acted.current = true;
    closeSearch();
    void run('tasks.compose', words ? { title: words } : {}, { via: 'search' });
  };
  const askTico = () => {
    acted.current = true;
    closeSearch();
    void run('tico.ask', { text: ask }, { via: 'search' });
  };
  const enter = () => {
    const mine = selected?.keys ? hits[ids.indexOf(selected.key)] : undefined;
    if (mine) return choose(mine);
    if (!words) return;
    if (opens) return choose(top);
    addTask();
  };
  // the results for the words Enter was pressed on are in: it does now what it would have done then
  const settle = useEffectEvent(() => {
    if (waiting.current === undefined || waiting.current !== q) return;
    waiting.current = undefined;
    enter();
  });
  useEffect(() => {
    if (!loading) settle();
  }, [loading]);

  const keys = (e: KeyboardEvent) => {
    // an input method's Enter commits the word being composed; Safari sends it after compositionend, as key code 229
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (columned && /^Arrow(Up|Down|Left|Right)$/.test(e.key) && count) {
      // the columns: up and down within one, left and right across them
      e.preventDefault();
      const col = on >= 0 ? starts.findLastIndex((st) => st <= on) : -1;
      const to = moveIn(
        lists.map((g) => g.hits.length),
        col >= 0 ? { col, row: on - starts[col]! } : null,
        e.key,
      );
      if (!to) return;
      const next = starts[to.col]! + to.row;
      select(next, true);
      document.getElementById(`pal-${next}`)?.scrollIntoView?.({ block: 'nearest' });
    } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && count) {
      e.preventDefault();
      const next = on >= 0 ? (on + (e.key === 'ArrowDown' ? 1 : count - 1)) % count : e.key === 'ArrowDown' ? 0 : count - 1;
      select(next, true);
      document.getElementById(`pal-${next}`)?.scrollIntoView?.({ block: 'nearest' });
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (selected?.keys || !words || !loading) enter();
      else waiting.current = q;
    }
  };
  const option = (i: number) => ({
    id: `pal-${i}`,
    role: 'option',
    'aria-selected': i === on,
    onPointerMove: () => ids[i] !== selected?.key && select(i, false),
    onClick: () => choose(hits[i]),
  });

  const row = (hit: SearchHit, i: number) => {
    const shown = shownTitle(hit, q);
    const tag = tags?.get(hit);
    const cls = ['sr', i === on && 'is-on', hit.ended && `is-${hit.ended}`].filter(Boolean).join(' ');
    return (
      <div key={hit.key} className={cls} {...option(i)}>
        <LeadOf lead={hit.lead} />
        <span>
          {hit.ended === 'done' && <span className="pal-mark">✓ </span>}
          {shown.number && <span className="pal-num">{shown.number} </span>}
          {highlight(shown.title, q).map((p, k) => (p.hit ? <mark key={k}>{p.text}</mark> : p.text))}
          {showsAside(hit, q, shared) && <span className="pal-aside"> {hit.aside}</span>}
          {hit.excerpt && <span className="pal-excerpt"> {hit.excerpt}</span>}
        </span>
        <em>{tag ? [tag, hit.meta].filter(Boolean).join(' · ') : (hit.meta ?? '')}</em>
      </div>
    );
  };
  // a Go to column's row: a section's page by its own name, set in under the section
  const goRow = (hit: SearchHit, i: number) => {
    const sub = isSubPage(hit);
    return (
      <div key={hit.key} className={['sr', sub && 'is-sub', i === on && 'is-on'].filter(Boolean).join(' ')} {...option(i)}>
        <LeadOf lead={sub ? undefined : hit.lead} />
        <span>{sub ? hit.name : hit.title}</span>
        <em />
      </div>
    );
  };
  // the open rows, a thin divider, then the done and closed ones
  const rows = (list: SearchHit[], from: number) =>
    list.map((h, k) => [
      h.ended && !list[k - 1]?.ended && k > 0 && <div key={`rule:${h.key}`} className="pal-rule" aria-hidden="true" />,
      row(h, from + k),
    ]);

  return (
    <Dialog.Popup
      ref={popup}
      className={['pal is-drop', under && 'is-under', under && grow && 'is-grow', columned && 'is-cols'].filter(Boolean).join(' ')}
      aria-label={copy.label}
      style={drop.under && cards ? undefined : ({ ...drop.style, ...(columned && { '--cols': words ? MAX_COLS : lists.length }) } as CSSProperties)}
      onPointerMove={() => {
        held.current = true;
      }}
      initialFocus={field}
      finalFocus={() => (!acted.current && restore?.isConnected && !restore.closest('[inert]') ? restore : false)}
    >
      <label className="pal-field" data-target="search:field">
        <Icon name="search" />
        <input
          ref={field}
          className="pal-text"
          type="text"
          value={q}
          placeholder={copy.label}
          aria-label={copy.label}
          role="combobox"
          aria-expanded={count > 0}
          aria-controls="pal-list"
          aria-activedescendant={on >= 0 ? `pal-${on}` : undefined}
          autoComplete="off"
          enterKeyHint={words && !opens && !selected?.keys ? 'enter' : 'go'}
          onChange={(e) => changeQuery(e.target.value)}
          onKeyDown={keys}
        />
        {q && <IconButton icon="close" label={copy.clear} size="sm" onClick={() => changeQuery('')} />}
      </label>
      {words && (
        <div className="pal-pills" role="group" aria-label={copy.kinds}>
          {[undefined, ...pills].map((p) => {
            const n = p?.hits.length ?? 0;
            return (
              <button
                key={p?.group ?? copy.all}
                type="button"
                className="pal-pill"
                aria-pressed={p === pill}
                aria-label={n ? `${p!.label} ${n}` : (p?.label ?? copy.all)}
                // the cursor stays in the field, so a phone's keyboard stays up
                onPointerDown={(e) => e.preventDefault()}
                onClick={() => {
                  // the pill shown pressed again is All again
                  setPicked(p && p !== pill ? p.group : undefined);
                  setSelected(undefined);
                }}
              >
                {p?.label ?? copy.all}
                {n > 0 && <i>{n}</i>}
              </button>
            );
          })}
        </div>
      )}
      <div className="pal-body">
        <div
          className={columned ? 'pal-list is-cols' : 'pal-list'}
          id="pal-list"
          role="listbox"
          data-testid="search-results"
          aria-label={words ? (pill?.label ?? copy.all) : copy.label}
        >
          {shown
            ? shown.map((c, ci) => {
                let next = starts[ci] ?? 0;
                return (
                  <div key={ci} className="pal-col">
                    {c.parts.map((g, pi) => {
                      const from = next;
                      next += g.hits.length;
                      return (
                        <div key={pi} role="group" aria-label={g.name} className="pal-set">
                          <div className="pal-group t-label">{g.name}</div>
                          {words ? rows(g.hits, from) : g.hits.map((h, k) => (g.name === GO_TO ? goRow(h, from + k) : row(h, from + k)))}
                        </div>
                      );
                    })}
                  </div>
                );
              })
            : words
            ? pill
              ? rows(hits, 0)
              : hits.map((h, k) => row(h, k))
            : lists.map((g, gi) => (
                <div key={g.name} role="group" aria-label={g.name} className="pal-set">
                  <div className="pal-group t-label">{g.name}</div>
                  {rows(g.hits, starts[gi] ?? 0)}
                </div>
              ))}
          {words && loading && (!count || (!columned && !pill)) && (
            <div className="sr pal-wait" role="status" aria-label={copy.finding}>
              <Skeleton className="sk-av" />
              <Skeleton width={62} />
              <em />
            </div>
          )}
          {words && !count && !loading && (
            <p className="sr-none">
              {copy.nothing} <b>{words}</b>
            </p>
          )}
        </div>
        {words && (
          <div className="pal-foot">
            <button type="button" className="pal-act" onClick={addTask}>
              {copy.add}
            </button>
            {ask && (
              <>
                <span className="pal-dot" aria-hidden="true">
                  ·
                </span>
                <button type="button" className="pal-act" aria-label={`${copy.ask} ${ask}`} onClick={askTico}>
                  <Avatar kind="agent" name="Tico" size={16} decorative dot={<Dot size={14} still />} />
                  {copy.askShort}
                </button>
              </>
            )}
            <span className="pal-enter" aria-hidden="true">
              ↵ {selected?.keys || opens ? copy.open : copy.addKey}
            </span>
          </div>
        )}
      </div>
    </Dialog.Popup>
  );
}

function LeadOf({ lead }: { lead: Lead | undefined }) {
  if (!lead) return <span />;
  if ('icon' in lead)
    return (
      <span className="tl-kind">
        <Icon name={lead.icon} />
      </span>
    );
  const f = lead.face;
  // the row's title says the name already
  return <Avatar decorative kind={f.bot ? 'agent' : 'person'} name={f.name ?? f.initials} initials={f.initials} hue={f.hue} size={22} />;
}
