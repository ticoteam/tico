import { Link, useLocation, useNavigate, useRouterState, type LinkProps } from '@tanstack/react-router';
import { useLayoutEffect, useRef, useState } from 'react';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { useStripSlot } from '@/shell/Sheet';
import { useDrawnPath } from './drawn';
import { roomOf, useEndRoom } from './endRoom';
import { sectionOf, sectionPageOf, type SectionPage } from './model';
import { fitTabs, scrollTabFor } from './stripFit';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];

export interface SectionStripProps {
  can?: (page: string) => boolean;
}

/** The open section's strip of pages over each of them (model.ts SECTIONS), its open page marked; nothing outside a
    section or in one with a single page (Calendar). A phone draws it over every page (Frame). It comes and goes with
    the page it stands over; inside the section the tab clicked is marked at once. */
export function SectionStrip({ can = () => true }: SectionStripProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  const drawn = useDrawnPath();
  const tab = useRouterState({ select: (s) => (s.matches.at(-1)?.search as { tab?: unknown } | undefined)?.tab });
  const section = sectionOf(drawn);
  const pages = section?.pages.filter((k) => can(k.id)) ?? [];
  if (!section || pages.length < 2) return null;
  const open = sectionPageOf(sectionOf(path) === section ? path : drawn);
  return <Row items={pages} open={open?.to} page={roomOf(drawn, tab, open?.to)} label={`${section.label} pages`} cls={`is-${section.id}`} />;
}

const same = (a: readonly number[] | null, b: readonly number[] | null) => a === b || (!!a && !!b && a.length === b.length && a.every((v, i) => v === b[i]));

/**
 * One row of the strip. On a computer the tabs that fit show and the rest go under "More" at the row's end, so no tab
 * is cut mid-word; the open one always shows. On a phone the row scrolls sideways and fades at the edge it runs off.
 */
function Row({ items, open, page, label, cls }: { items: SectionPage[]; open: string | undefined; page: string | undefined; label: string; cls: string }) {
  const cards = useCards();
  const slot = useStripSlot();
  const navigate = useNavigate();
  const row = useRef<HTMLDivElement>(null);
  const end = useRef<HTMLDivElement>(null);
  // null: every tab shows
  const [shown, setShown] = useState<number[] | null>(null);
  const on = items.findIndex((k) => k.to === open);
  const key = items.map((k) => k.label).join('|');
  useEndRoom(end, cards ? undefined : page);

  useLayoutEffect(() => {
    const el = row.current;
    if (!el || cards) {
      setShown(null);
      return;
    }
    const measure = () => {
      const tabs = [...el.querySelectorAll<HTMLElement>(':scope>.doc-tab:not(.is-more)')];
      const gap = Number.parseFloat(getComputedStyle(el).columnGap) || 0;
      const fit = fitTabs(
        tabs.map((t) => t.offsetWidth),
        gap,
        el.clientWidth,
        el.querySelector<HTMLElement>('.is-more')?.offsetWidth ?? 0,
        on,
      );
      const next = fit.length === tabs.length ? null : fit;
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
  }, [cards, on, key]);

  // a phone's row scrolls to the open tab and fades at the edge it runs off, the left too once scrolled
  useLayoutEffect(() => {
    const el = row.current;
    if (!el || !cards) return;
    const active = el.querySelector<HTMLElement>(':scope > .doc-tab.is-on');
    if (active) {
      const box = el.getBoundingClientRect();
      const tab = active.getBoundingClientRect();
      const target = scrollTabFor(el, { left: tab.left - box.left + el.scrollLeft, right: tab.right - box.left + el.scrollLeft });
      if (target !== null) el.scrollLeft = target;
    }
    const mark = () => {
      el.classList.toggle('is-scrolled', el.scrollLeft > 0);
      el.classList.toggle('is-end', el.scrollLeft + el.clientWidth >= el.scrollWidth - 1);
    };
    mark();
    el.addEventListener('scroll', mark, { passive: true });
    return () => el.removeEventListener('scroll', mark);
  }, [cards, on, key]);

  // drawn hidden while every tab fits, so the row knows its width before it needs it
  const more = (hidden: boolean) => (
    <button type="button" className="doc-tab is-more" tabIndex={hidden ? -1 : undefined}>
      <span>More</span>
      <Icon name="chevdown" />
    </button>
  );
  const over = shown ? items.filter((_, i) => !shown.includes(i)) : [];
  return (
    <nav className={`page-tabs pk-tabs desk-kids ${cls}`} aria-label={label}>
      <div className="docs" ref={row}>
        {items.map((k, i) => {
          const isOn = i === on;
          const hid = !!shown && !shown.includes(i);
          return (
            <Link
              key={k.to}
              className={['doc-tab', isOn && 'is-on', hid && 'is-over'].filter(Boolean).join(' ')}
              to={to(k.to)}
              activeOptions={k === items[0] ? { exact: true } : undefined}
              aria-current={isOn ? 'page' : undefined}
              aria-hidden={hid || undefined}
              tabIndex={hid ? -1 : undefined}
            >
              <span data-t={k.label}>{k.label}</span>
            </Link>
          );
        })}
        {!cards && (
          <span className={over.length ? 'desk-kids-more' : 'desk-kids-more is-over'} aria-hidden={over.length ? undefined : true}>
            {over.length ? (
              <Menu trigger={more(false)}>
                {over.map((k) => (
                  <MenuItem key={k.to} label={k.label} onSelect={() => void navigate({ to: to(k.to) })} />
                ))}
              </Menu>
            ) : (
              more(true)
            )}
          </span>
        )}
      </div>
      {!cards && (
        <div className="desk-kids-end" ref={end}>
          <div className="desk-kids-host" ref={slot?.setHost} />
        </div>
      )}
    </nav>
  );
}
