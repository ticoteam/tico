import { createContext, Fragment, use, type ReactNode } from 'react';
import { isMac } from '@/actions';
import { Dot } from '@/tico/dot';
import { Link } from '@/kit/Link';
import { Avatar, type AvatarKind } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop } from '@/kit/Menu';
import { Tooltip, TooltipGroup } from '@/kit/Tooltip';
import type { Company } from './companies';
import { useHistoryNav } from './historyNav';
import './TitleBar.css';

/* The desktop's title bar (J1c, Dec 2), the row above the rail and the stage (on the Mac app, beside the window's
   buttons): the companies over the rail, Back and Forward against search, search in the middle, and at the end where
   you are (the trail, with its recent views) and you. Every company's mark (only the desktop app holds the list; a
   browser shows this one): this one with its name and the wheel to its settings, another switches the window to it,
   and a faint + adds one (desktop only). After a hairline, your face opens your menu (you, Sign out).
   Phones keep the menu's pick (Menu.tsx). */

/** The trail the frame draws (Trail), given to the title bar for its end, before you. */
export const TitleTrail = createContext<ReactNode>(null);

export interface TitleBarProps {
  /** This company's name. */
  company: string;
  /** Every company, from the desktop app; null in a browser. */
  companies: Company[] | null;
  /** Opens search; `pointer` when a pointer pressed it (not Enter or Space on it), so the palette grows from it. */
  onSearch: (pointer: boolean) => void;
  /** This company's settings; none for a person who may not open them. */
  onSettings?: () => void;
  onSwitch: (id: string) => void;
  /** Add a company; desktop only. */
  onAdd?: () => void;
  me: { name: string; kind: AvatarKind; hue: number; short: string; blank?: boolean };
  /** Your rows: you, Sign out. */
  accountMenu?: ReactNode;
}

const initial = (name: string) => name.slice(0, 1).toUpperCase();

/* Back and Forward, against search (historyNav.ts): faint and unpressable when there is no step that way in the app */
function BackForward() {
  const nav = useHistoryNav();
  const mac = isMac();
  return (
    <div className="shell-nav" role="group" aria-label="History">
      <IconButton
        icon="arrow"
        label={mac ? 'Back (⌘[)' : 'Back (Alt+←)'}
        aria-keyshortcuts={mac ? 'Meta+[' : 'Alt+ArrowLeft'}
        size="sm"
        quiet
        className="shell-back"
        disabled={!nav.canBack}
        onClick={nav.back}
      />
      <IconButton
        icon="arrow"
        label={mac ? 'Forward (⌘])' : 'Forward (Alt+→)'}
        aria-keyshortcuts={mac ? 'Meta+]' : 'Alt+ArrowRight'}
        size="sm"
        quiet
        disabled={!nav.canForward}
        onClick={nav.forward}
      />
    </div>
  );
}

export function TitleBar(p: TitleBarProps) {
  const list = p.companies ?? [{ id: '', name: p.company, active: true, self: true, needs: 0 }];
  const you = (
    <button type="button" className="shell-me" data-target="shell:me" aria-label={p.me.name || 'Account'} title={p.me.name || 'Account'}>
      <Avatar decorative kind="person" name={p.me.name} initials={p.me.short} hue={p.me.hue} blank={p.me.blank} size={22} />
    </button>
  );
  const trail = use(TitleTrail);
  return (
    <>
      <div className="shell-title-start">
        <Link href="/fleet" className="shell-logo" aria-label="Tico Home">
          <Dot size={25} plain />
          <span>Tico</span>
        </Link>
        <TooltipGroup>
          <div className="shell-cos" role="group" aria-label="Companies">
            {list.map((c) =>
              c.self ? (
                <Fragment key={c.id || 'here'}>
                  <span className="co-mark is-here" aria-hidden="true">
                    {initial(c.name)}
                  </span>
                  <span className="shell-co-name">{c.name}</span>
                  {p.onSettings ? <IconButton icon="gear" label={c.name ? `${c.name} settings` : 'Settings'} size="sm" quiet className="shell-co-gear" onClick={p.onSettings} /> : null}
                </Fragment>
              ) : (
                <Tooltip key={c.id} label={c.name} side="bottom">
                  <button type="button" className="co-mark shell-co" aria-label={c.name} onClick={() => p.onSwitch(c.id)}>
                    {initial(c.name)}
                    {c.needs ? <FlowMark size={8} className="shell-co-needs" /> : null}
                  </button>
                </Tooltip>
              ),
            )}
            {p.onAdd ? (
              <Tooltip label="Add company" side="bottom">
                <button type="button" className="shell-co-add" aria-label="Add company" onClick={p.onAdd}>
                  <Icon name="plus" />
                </button>
              </Tooltip>
            ) : null}
          </div>
        </TooltipGroup>
        <BackForward />
      </div>
      <button type="button" className="shell-search" onClick={(e) => p.onSearch(e.detail > 0)} aria-label={`Search ${p.company}`} aria-keyshortcuts={isMac() ? 'Meta+K' : 'Control+K'}>
        <Icon name="search" />
        <span className="shell-search-text">Search {p.company}</span>
        <kbd>{isMac() ? '⌘K' : 'Ctrl K'}</kbd>
      </button>
      <div className="shell-title-end">
        {trail}
        <span className="shell-title-rule" aria-hidden="true" />
        {p.accountMenu ? (
          <Drop trigger={you} side="bottom" align="end">
            {p.accountMenu}
          </Drop>
        ) : (
          you
        )}
      </div>
    </>
  );
}
