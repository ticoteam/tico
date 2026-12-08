import { Link, useLocation, useNavigate, type LinkProps } from '@tanstack/react-router';
import { useLayoutEffect, useRef, useState } from 'react';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { KIDS } from '@/shell/Menu';
import { isCompany } from './model';
import { fitTabs, scrollTabFor } from './stripFit';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
const under = (base: string) => (path: string) => path === base || path.startsWith(`${base}/`);

interface Sub {
  id: string;
  label: string;
  to: string;
  count?: 'improve';
}
/* Company's pages, Overview first; the company module pages (Menu's KIDS) last, in the old menu's order. */
const SUBS: Sub[] = [
  { id: 'company', label: 'Overview', to: '/company' },
  { id: 'rules', label: 'Rules', to: '/rules' },
  { id: 'calendar', label: 'Calendar', to: '/calendar' },
  { id: 'library', label: 'Library', to: '/library' },
  { id: 'alignment', label: 'Alignment', to: '/alignment' },
  { id: 'improve', label: 'Improve', to: '/improve', count: 'improve' },
  { id: 'company/routines', label: 'Automations', to: '/company/routines' },
  { id: 'permissions', label: 'Permissions', to: '/permissions' },
  { id: 'limits', label: 'Limits', to: '/limits' },
  ...(KIDS.company ?? []).filter((k) => k !== 'Routines').map((k) => ({ id: `company/${k.toLowerCase()}`, label: k, to: `/company/${k.toLowerCase()}` })),
];

export interface CompanyStripProps {
  can?: (page: string) => boolean;
  counts?: { improve?: number };
}

/** Company's strip of pages over each of them, and Library's own pages under it on Library; nothing on any other page
    (a phone draws it over every page, Frame). */
export function CompanyStrip({ can = () => true, counts = {} }: CompanyStripProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  if (!isCompany(path)) return null;
  const onOf = (t: string) => (t === '/company' ? path === '/company' || path === '/company/' : under(t)(path));
  const library = under('/library')(path)
    ? (KIDS.library ?? []).filter((k) => can(`library/${k.toLowerCase()}`)).map((k) => ({ id: k, label: k, to: `/library/${k.toLowerCase()}` }))
    : [];
  return (
    <>
      <Row items={SUBS.filter((s) => can(s.id))} counts={counts} onOf={onOf} label="Company pages" cls="is-company" />
      {library.length ? <Row items={library} counts={counts} onOf={onOf} label="Library pages" cls="is-library" /> : null}
    </>
  );
}

const same = (a: readonly number[] | null, b: readonly number[] | null) => a === b || (!!a && !!b && a.length === b.length && a.every((v, i) => v === b[i]));

/**
 * One row of the strip. On a computer the tabs that fit show and the rest go under "More" at the row's end, so no tab
 * is cut mid-word; the open one always shows. On a phone the row scrolls sideways and fades at the edge it runs off.
 */
function Row({ items, counts, onOf, label, cls }: { items: Sub[]; counts: { improve?: number }; onOf: (to: string) => boolean; label: string; cls: string }) {
  const cards = useCards();
  const navigate = useNavigate();
  const row = useRef<HTMLDivElement>(null);
  // null: every tab shows
  const [shown, setShown] = useState<number[] | null>(null);
  const on = items.findIndex((k) => onOf(k.to));
  const nOf = (k: Sub) => (k.count ? counts[k.count] : undefined);
  const key = items.map((k) => `${k.label}${nOf(k) ?? ''}`).join('|');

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
          const n = nOf(k);
          return (
            <Link
              key={k.to}
              className={['doc-tab', isOn && 'is-on', hid && 'is-over'].filter(Boolean).join(' ')}
              to={to(k.to)}
              activeOptions={k.to === '/company' ? { exact: true } : undefined}
              aria-current={isOn ? 'page' : undefined}
              aria-label={n ? `${k.label}, ${n}` : undefined}
              aria-hidden={hid || undefined}
              tabIndex={hid ? -1 : undefined}
            >
              <span data-t={k.label}>{k.label}</span>
              {n ? <span className="desk-kid-n">{n > 99 ? '99+' : n}</span> : null}
            </Link>
          );
        })}
        {!cards && (
          <span className={over.length ? 'desk-kids-more' : 'desk-kids-more is-over'} aria-hidden={over.length ? undefined : true}>
            {over.length ? (
              <Menu trigger={more(false)}>
                {over.map((k) => {
                  const n = nOf(k);
                  return <MenuItem key={k.to} label={k.label} meta={n ? String(n > 99 ? '99+' : n) : undefined} onSelect={() => void navigate({ to: to(k.to) })} />;
                })}
              </Menu>
            ) : (
              more(true)
            )}
          </span>
        )}
      </div>
    </nav>
  );
}
