import type { ReactNode } from 'react';
import { List } from '@/pagekinds';
import { NO_ACCESS, useAdminAccess } from './parts';

export interface AdminOnlyProps {
  /** The page's name and address, for its head while it waits and for its no-access body. */
  title: string;
  path: string;
  children: ReactNode;
}

/** A page for owners and admins, and for anyone in a dev build. A member gets the page kind's no-access body, and the
    children mount only once allowed, so a lazy page's code is not fetched for a member. */
export function AdminOnly({ title, path, children }: AdminOnlyProps) {
  const admin = useAdminAccess();
  if (import.meta.env.DEV || admin) return children;
  return <List title={title} path={path} state={admin === undefined ? 'loading' : 'no-access'} noAccess={NO_ACCESS} sections={null} />;
}
