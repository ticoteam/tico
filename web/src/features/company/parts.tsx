import { Link } from '@tanstack/react-router';
import { useState, type ReactNode } from 'react';
import { refusal as shared, useAction, type Result } from '@/actions';
import { ApiError } from '@/api/client';
import { useActorIdentity, useWorking } from '@/data/directory';
import { Avatar, type AvatarSize } from '@/kit/Avatar';
import { FoldButton } from '@/kit/SectionHead';
import { toast, type ToastInput } from '@/kit/Toast';
import { idWords } from '@/lib/actors';
import type { PageState } from '@/pagekinds';

/* The small parts Company, Products and Risk share, ported from pages/3-company/company.js and
   pages/10-records/records.js. */

const bare = (id: string) => id.slice(id.indexOf(':') + 1);

/** A teammate's face by actor id ('human:<id>', 'bot:<slug>', or a bare slug). */
export function Face({ id, size = 22, live }: { id: string | null | undefined; size?: AvatarSize; live?: boolean }) {
  const a = useActorIdentity(id);
  const working = useWorking(id ?? '');
  if (!id) return null;
  return <Avatar kind={a?.kind ?? (id.startsWith('bot:') ? 'agent' : 'person')} name={a?.name ?? idWords(id)} hue={a?.hue} size={size} live={live ?? working} />;
}

/** A teammate's name by actor id. */
export function NameOf({ id }: { id: string | null | undefined }) {
  const a = useActorIdentity(id);
  return <>{a?.name ?? (id ? idWords(id) : '')}</>;
}

/** Where a teammate's page is: `/team/<slug or id>`. */
export const teamPath = (id: string) => {
  const b = bare(id);
  return `/team/${encodeURIComponent(b)}`;
};

/** A link to an address the route tree may not list yet (a tab, a page another builder owns). */
export function Go({ to, search, className, title, children, ...rest }: { to: string; search?: Record<string, string | undefined>; className?: string; title?: string; children: ReactNode; 'aria-label'?: string; 'data-target'?: string }) {
  return (
    <Link to={to as never} search={search as never} className={className} title={title} {...rest}>
      {children}
    </Link>
  );
}

/** A section of a panel (company.js pnlSec): its name, bigger than its rows, folds it; a muted count follows, and quiet
    buttons sit at its right. Folded, its rows are not drawn. */
export function PanelSection({ name, count, actions, target, children }: { name: string; count?: number; actions?: ReactNode; target?: string; children: ReactNode }) {
  const [open, setOpen] = useState(true);
  return (
    <section className={open ? 'rail-sec' : 'rail-sec is-shut'} aria-label={name} data-target={target}>
      <h3>
        <FoldButton name={name} count={count} open={open} onToggle={() => setOpen(!open)} />
        {actions}
      </h3>
      {open && children}
    </section>
  );
}

/** A link that sets `?panel=` on this address; Back closes it. */
export function PanelLink({ panel, className, title, children, ...rest }: { panel: string; className?: string; title?: string; children: ReactNode; 'data-target'?: string; 'aria-label'?: string }) {
  return (
    <Link to="." search={((prev: Record<string, unknown>) => ({ ...prev, panel })) as never} className={className} title={title} {...rest}>
      {children}
    </Link>
  );
}

/** A read's page state. A refusal (403) is no access, without Try again; a read paused offline with nothing to show
    is a fault with Try again, not a skeleton that never ends. */
export const readState = (q: { isPending: boolean; isError: boolean; error: unknown; fetchStatus: string }, empty = false): PageState =>
  q.isError
    ? q.error instanceof ApiError && q.error.status === 403
      ? 'no-access'
      : 'fault'
    : q.isPending
      ? q.fetchStatus === 'paused'
        ? 'fault'
        : 'loading'
      : empty
        ? 'empty'
        : 'ready';

/** A refusal's toast: "Couldn't save", then the server's reason. A bare code is never shown, not even made readable. */
export function refusal(r: Result): ToastInput {
  if (r.error === 'librarian') return { text: 'The Librarian is not running yet', kind: 'failed' };
  return shared(r, r.error?.startsWith('bad_input') ? 'Check the fields' : "Couldn't save", 'Not allowed');
}

/** Run one of this feature's actions from a click; a refusal says why (the change is already taken back). */
export function useDo(id: string) {
  const a = useAction(id);
  return {
    pending: a.pending,
    run: async (input: unknown): Promise<boolean> => {
      const r = await a.run(input);
      if (!r.ok) toast(refusal(r));
      return r.ok;
    },
  };
}

/** Dollars, whole: '$1,284', '−$500'. Money from a figure, not from a ledger, so no cents. */
export function usd(v: number): string {
  const rounded = Math.round(Math.abs(v));
  return `${v < 0 && rounded > 0 ? '−' : ''}$${rounded.toLocaleString('en-US')}`;
}

/** A short dollar figure for a strip: '$2.4B', '$310M', '$48k'. */
export function usdShort(v: number): string {
  const a = Math.abs(v);
  const sign = v < 0 ? '−' : '';
  if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(1).replace(/\.0$/, '')}B`;
  if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(1).replace(/\.0$/, '')}M`;
  if (a >= 1e4) return `${sign}$${Math.round(a / 1e3)}k`;
  return usd(v);
}
