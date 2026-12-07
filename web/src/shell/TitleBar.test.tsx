import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { MenuItem } from '@/kit/Menu';
import { TitleBar, TitleTrail, type TitleBarProps } from './TitleBar';
import type { Company } from './companies';

const ME = { name: 'Maya Okafor', kind: 'person' as const, hue: 200, short: 'MO' };
const ALL: Company[] = [
  { id: 'c1', name: 'Fernhill', active: true, self: true, needs: 0 },
  { id: 'c2', name: 'Okafor Garden Tours', active: false, self: false, needs: 2 },
  { id: 'c3', name: 'Lumen', active: false, self: false, needs: 0 },
];
const bar = (p: Partial<TitleBarProps> = {}) => {
  const props: TitleBarProps = { company: 'Fernhill', companies: ALL, onSearch: vi.fn(), onSwitch: vi.fn(), me: ME, ...p };
  render(
    <header className="shell-title">
      <TitleBar {...props} />
    </header>,
  );
  return props;
};
const row = () => screen.getByRole('group', { name: 'Companies' });

describe('the title bar (J1c)', () => {
  it('searches the company from the middle, with the one search the shortcut opens', () => {
    const p = bar();
    const search = screen.getByRole('button', { name: 'Search Fernhill' });
    expect(search.querySelector('kbd')?.textContent).toMatch(/^(⌘K|Ctrl K)$/);
    expect(search.getAttribute('aria-keyshortcuts')).toMatch(/^(Meta|Control)\+K$/);
    // Enter or Space on it (a click with no presses): the palette is simply there; a pointer's press: it grows from it
    fireEvent.click(search);
    expect(p.onSearch).toHaveBeenLastCalledWith(false);
    fireEvent.click(search, { detail: 1 });
    expect(p.onSearch).toHaveBeenLastCalledWith(true);
  });

  it('shows every company in order: this one by mark and name with its wheel, the others by mark; a mark switches to it', () => {
    const p = bar({ onSettings: vi.fn() });
    const r = row();
    expect([...r.children].map((c) => c.textContent)).toEqual(['F', 'Fernhill', '', 'O', 'L']);
    // the wheel sits right after the name and opens this company's settings
    const wheel = within(r).getByRole('button', { name: 'Fernhill settings' });
    expect(wheel.previousElementSibling?.textContent).toBe('Fernhill');
    fireEvent.click(wheel);
    expect(p.onSettings).toHaveBeenCalledOnce();
    // another company: its mark alone, named for a screen reader and a tip; the Flow mark while something waits there
    const other = within(r).getByRole('button', { name: 'Okafor Garden Tours' });
    expect(within(other).getByRole('img', { name: 'Waits on you' })).toBeTruthy();
    expect(within(r).getByRole('button', { name: 'Lumen' }).querySelector('.dot')).toBeNull();
    fireEvent.click(other);
    expect(p.onSwitch).toHaveBeenCalledWith('c2');
    // this company is not a button: nothing to switch to
    expect(within(r).queryByRole('button', { name: 'Fernhill' })).toBeNull();
  });

  it('adds a company from a small + after the marks, on the desktop only', () => {
    const add = vi.fn();
    bar({ onAdd: add });
    const plus = within(row()).getByRole('button', { name: 'Add company' });
    expect(row().lastElementChild).toBe(plus);
    fireEvent.click(plus);
    expect(add).toHaveBeenCalledOnce();
  });

  it('in a browser shows this company alone, with no + and, for one who may not open settings, no wheel', () => {
    bar({ companies: null });
    expect([...row().children].map((c) => c.textContent)).toEqual(['F', 'Fernhill']);
    expect(within(row()).queryAllByRole('button')).toHaveLength(0);
  });

  it('opens your menu from your face, after a hairline', async () => {
    bar({ accountMenu: <MenuItem label="Sign out" onSelect={() => undefined} /> });
    const you = screen.getByRole('button', { name: 'Maya Okafor' });
    expect(you.previousElementSibling?.className).toBe('shell-title-rule');
    expect(you.querySelector('.av.is-person')).toBeTruthy(); // round
    fireEvent.click(you);
    expect(within(await screen.findByRole('menu')).getByRole('menuitem', { name: 'Sign out' })).toBeTruthy();
  });

  it('reads companies, search, then the trail and you: the companies at the start over the rail, the trail before the hairline', () => {
    const props: TitleBarProps = { company: 'Fernhill', companies: ALL, onSearch: vi.fn(), onSwitch: vi.fn(), me: ME };
    const { container } = render(
      <header className="shell-title">
        <TitleTrail value={<nav className="shell-trail" aria-label="Breadcrumb" />}>
          <TitleBar {...props} />
        </TitleTrail>
      </header>,
    );
    const parts = [...container.querySelector('.shell-title')!.children];
    expect(parts.map((el) => el.className)).toEqual(['shell-title-start', 'shell-search', 'shell-title-end']);
    expect(row().closest('.shell-title-start')).toBe(parts[0]);
    const end = [...parts[2]!.children].map((el) => el.className);
    expect(end).toEqual(['shell-trail', 'shell-title-rule', 'shell-me']);
  });

  it('has no hover magnification or pop-out card: a company mark keeps its size and only a tip names it', () => {
    bar();
    const other = within(row()).getByRole('button', { name: 'Okafor Garden Tours' });
    fireEvent.pointerEnter(other);
    fireEvent.mouseMove(other);
    expect(other.getAttribute('style')).toBeNull();
    expect(document.querySelector('.genie, [role="dialog"]')).toBeNull();
  });
});
