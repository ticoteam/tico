import { createFileRoute, redirect, useNavigate } from '@tanstack/react-router';
import { useEffect } from 'react';
import { landing } from '@/features/start/routing';
import { modeFor } from '@/shell';

// The landing address. Signed in on a computer: the Assistant, Tico's chat, across the stage (shell/desk); on a phone,
// Tasks. A team the address names (`?team=`, where old team links land) goes to Team with it, Add teammate (`?add=`)
// kept. While setup is owed, Tico's chat holds it. Not signed in, nothing here: the root's gate sends the person to
// sign in and back to this address.
export const Route = createFileRoute('/')({
  beforeLoad: async ({ context: { queryClient }, search }) => {
    const { team, add } = search as { team?: unknown; add?: unknown };
    const kept = { ...(team ? { team } : {}), ...(add ? { add } : {}) };
    const land = await landing(queryClient);
    if (!land) return;
    if (team) throw redirect({ to: '/team', search: kept, replace: true } as never);
    if (modeFor(window.innerWidth) === 'sheets') return;
    throw redirect({ to: '/tasks', search: kept, replace: true } as never);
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
