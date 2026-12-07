import { createFileRoute, redirect, useNavigate } from '@tanstack/react-router';
import { useEffect } from 'react';
import { landing } from '@/features/start/routing';
import { modeFor } from '@/shell';

// The landing address. Signed in on a computer: Team in the Workspace beside Tico's chat (shell/desk), a team the
// address names (`?team=`, where old team links land) and Add teammate (`?add=`) on it; on a phone, Tasks, which
// takes both along. While setup is owed, Tico's chat holds it. Not signed in, nothing here: the root's gate sends the
// person to sign in and back to this address.
export const Route = createFileRoute('/')({
  beforeLoad: async ({ context: { queryClient }, search }) => {
    const land = await landing(queryClient);
    if (!land) return;
    if (modeFor(window.innerWidth) === 'sheets') return;
    const { team, add } = search as { team?: unknown; add?: unknown };
    throw redirect({ to: '/tasks', search: { ...(team ? { team } : {}), ...(add ? { add } : {}) }, replace: true } as never);
  },
  component: Landing,
});

/* The root already open on a computer, narrowed to a phone: the desk draws no page here, so this is drawn first as the
   phone's cards take over, and lands on Tasks as a phone's first load does. */
function Landing() {
  const navigate = useNavigate();
  useEffect(() => {
    if (modeFor(window.innerWidth) === 'cards') void navigate({ to: '/tasks', replace: true });
  }, [navigate]);
  return null;
}
