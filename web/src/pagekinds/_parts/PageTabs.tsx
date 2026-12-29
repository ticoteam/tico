import { createLink, useLocation, useNavigate, type LinkProps } from '@tanstack/react-router';
import { useEffect, useLayoutEffect, useRef, useState, type AnchorHTMLAttributes, type KeyboardEvent, type ReactNode, type Ref } from 'react';
import { Count } from '@/kit/Count';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { pageSearch } from '@/lib';
import type { PageTab } from '@/pagekinds/types';
import { fitTabs, rowMarks, scrollFor, stepTab } from './tabFit';

export interface PageTabsProps {
  tabs: readonly PageTab[];
  /** Names the row for a screen reader; the page's title by default. */
  label: string;
  /** At the row's end: the controls that act on the open tab (a version, Add). */
  after?: ReactNode;
}

const trim = (p: string) => (p.length > 1 ? p.replace(/\/+$/, '') : p);
const same = (a: readonly number[] | null, b: readonly number[] | null) => a === b || (!!a && !!b && a.length === b.length && a.every((v, i) => v === b[i]));

/**
 * On at its address (or under it, when not exact), and while the address's search matches the tab's own for every key
 * the row's tabs use: a tab with no search of its own is off once a sibling's `?tab=` is in the address.
 */
function isOn(t: PageTab, path: string, search: Record<string, unknown>, rowKeys: readonly string[]): boolean {
  const here = trim(path);
  const there = trim(t.to.split('?')[0] ?? t.to);
  const pathOn = (t.exact ?? true) ? here === there : here === there || here.startsWith(`${there}/`);
  return pathOn && rowKeys.every((k) => String(search[k] ?? '') === (t.search?.[k] ?? ''));
}

/* The router marks a link current by its own test, in which a tab with no search of its own still matches while a
   sibling's `?at=` is open. The row decides alone: the anchor drops the router's marks and takes `on`, and no `active`
   class is added beside `is-on`. */
const NO_ACTIVE = {};
type TabAnchorProps = AnchorHTMLAttributes<HTMLAnchorElement> & { on: boolean; ref?: Ref<HTMLAnchorElement>; 'data-status'?: string };
function TabAnchor({ on, 'aria-current': _current, 'data-status': _status, ...rest }: TabAnchorProps) {
  return <a {...rest} aria-current={on ? 'page' : undefined} />;
}
const TabLink = createLink(TabAnchor);

/** Sets the row's fade marks from where it is scrolled (phone sideways scroll). */
function mark(row: HTMLElement, phone: boolean) {
  const m = rowMarks(row, phone);
  row.classList.toggle('is-long', m.long);
  row.classList.toggle('is-scrolled', m.scrolled);
  row.classList.toggle('is-end', m.end);
}

/**
 * The one tab row: underlined, right under the head, one line that never wraps. On desktop the tabs that fit stay open
 * and any overflow collects under a "More" menu at the row's end (matching SectionStrip), keeping the open tab visible.
 * On a phone the row scrolls sideways and fades where it runs off.
 */
export function PageTabs({ tabs, label, after }: PageTabsProps) {
  const cards = useCards();
  const navigate = useNavigate();
  // the page's own address: a task opened over it draws nothing here
  const at = useLocation({ select: (l) => ({ pathname: l.pathname, search: pageSearch(l.search as Record<string, unknown>) as Record<string, string | number | boolean> }), structuralSharing: true });
  const search = at.search as Record<string, unknown>;
  const rowKeys = [...new Set(tabs.flatMap((t) => Object.keys(t.search ?? {})))];
  // a page opened from a thread keeps it beside every tab (lib besideThread)
  const beside = search.via === 'thread' && typeof search.chat === 'string' ? { chat: search.chat, via: 'thread' } : null;
  const keyOf = (t: PageTab) => `${t.to}?${new URLSearchParams(t.search).toString()}`;
  const onIdx = tabs.findIndex((t) => t.on ?? isOn(t, at.pathname, search, rowKeys));
  const onKey = onIdx >= 0 ? keyOf(tabs[onIdx]!) : '';
  const row = useRef<HTMLDivElement>(null);
  // null: every tab shows on desktop
  const [shown, setShown] = useState<number[] | null>(null);
  const sig = tabs.map((t) => `${t.label}${t.count ?? ''}`).join('|');

  const over = !cards && shown ? tabs.filter((_, i) => !shown.includes(i)) : [];
  const overCount = over.reduce((sum, t) => sum + (t.count ?? 0), 0);

  // desktop: fit as many tabs as cleanly fit, moving the rest into More; again, before the paint, once More has the
  // count of those (it is wider then)
  useLayoutEffect(() => {
    const el = row.current;
    if (!el || cards) {
      setShown(null);
      return;
    }
    const measure = () => {
      const els = [...el.querySelectorAll<HTMLElement>(':scope > .doc-tab:not(.is-more)')];
      const gap = Number.parseFloat(getComputedStyle(el).columnGap) || 0;
      const fit = fitTabs(
        els.map((t) => t.offsetWidth),
        gap,
        el.clientWidth,
        el.querySelector<HTMLElement>('.is-more')?.offsetWidth ?? 0,
        onIdx,
      );
      const next = fit.length === els.length ? null : fit;
      setShown((prev) => (same(prev, next) ? prev : next));
    };
    measure();
    let live = true;
    void document.fonts?.ready.then(() => live && measure());
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    ro?.observe(el);
    return () => {
      live = false;
      ro?.disconnect();
    };
  }, [cards, onIdx, sig, overCount]);

  // phone: keep the open tab in view and fade where the strip runs off
  useLayoutEffect(() => {
    const el = row.current;
    if (!el || !cards) return;
    const on = el.querySelector<HTMLElement>('.doc-tab.is-on');
    const box = el.getBoundingClientRect();
    const tab = on?.getBoundingClientRect();
    const span = tab ? { left: tab.left - box.left + el.scrollLeft, right: tab.right - box.left + el.scrollLeft } : null;
    const to = scrollFor(el, span, true);
    if (to !== null) el.scrollLeft = to;
    mark(el, true);
  }, [cards, onKey, sig]);

  useEffect(() => {
    const el = row.current;
    if (!el || !cards) return;
    const update = () => mark(el, true);
    el.addEventListener('scroll', update, { passive: true });
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
    ro?.observe(el);
    return () => {
      el.removeEventListener('scroll', update);
      ro?.disconnect();
    };
  }, [cards]);

  const walk = (e: KeyboardEvent<HTMLDivElement>) => {
    const links = [...e.currentTarget.querySelectorAll<HTMLElement>('.doc-tab:not(.is-over)')].filter(
      (el) => !el.closest('.is-over'),
    );
    const next = stepTab(links.indexOf(e.target as HTMLElement), links.length, e.key);
    if (next === null || !links.includes(e.target as HTMLElement)) return;
    e.preventDefault();
    links[next]?.focus();
  };

  const moreBtn = (hidden: boolean) => (
    <button
      type="button"
      className="doc-tab is-more"
      aria-label={overCount > 0 ? `More pages, ${overCount}` : 'More pages'}
      tabIndex={hidden ? -1 : undefined}
    >
      <span>More</span>
      {overCount > 0 && <Count n={overCount} />}
      <Icon name="chevdown" />
    </button>
  );

  return (
    <nav className={after ? 'page-tabs pk-tabs has-after' : 'page-tabs pk-tabs'} aria-label={label}>
      <div className="docs" ref={row} onKeyDown={walk}>
        {tabs.map((t, i) => {
          const on = i === onIdx;
          const hid = !cards && !!shown && !shown.includes(i);
          return (
            <TabLink
              key={keyOf(t)}
              className={['doc-tab', on && 'is-on', hid && 'is-over'].filter(Boolean).join(' ')}
              on={on}
              activeProps={NO_ACTIVE}
              to={t.to as LinkProps['to']}
              search={(beside ? { ...t.search, ...beside } : t.search) as never}
              data-target={t.target}
              aria-hidden={hid || undefined}
              tabIndex={hid ? -1 : undefined}
            >
              {t.mark}
              <span data-t={t.label}>{t.label}</span>
              {t.count !== undefined && <Count n={t.count} />}
            </TabLink>
          );
        })}
        {!cards && (
          <span className={over.length ? 'pk-tabs-more' : 'pk-tabs-more is-over'} aria-hidden={over.length ? undefined : true}>
            {over.length ? (
              <Menu trigger={moreBtn(false)}>
                {over.map((t) => (
                  <MenuItem
                    key={keyOf(t)}
                    label={t.label}
                    meta={t.count ? String(t.count > 99 ? '99+' : t.count) : undefined}
                    onSelect={() =>
                      void navigate({
                        to: t.to as LinkProps['to'],
                        search: (beside ? { ...t.search, ...beside } : t.search) as never,
                      })
                    }
                  />
                ))}
              </Menu>
            ) : (
              moreBtn(true)
            )}
          </span>
        )}
      </div>
      {after}
    </nav>
  );
}
