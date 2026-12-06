import { createFileRoute, redirect, useNavigate } from '@tanstack/react-router';
import { useEffect } from 'react';
import { landing } from '@/features/start/routing';
import { modeFor } from '@/shell';

// The landing address. Signed in on a computer: Tico's chat alone (the chat-first desk, shell/desk); on a phone, Tasks
// (Needs you on top). While setup is owed, Tico's chat holds it. Not signed in, nothing here: the root's gate sends the
// person to sign in and back to this address. A team the address names (`?team=`, where old team links land) and Add
// teammate (`?add=`) come along to Tasks.
export const Route = createFileRoute('/')({
  beforeLoad: async ({ context: { queryClient }, search }) => {
    const land = await landing(queryClient);
    if (!land) return;
    const { team, add } = search as { team?: unknown; add?: unknown };
    if (modeFor(window.innerWidth) === 'sheets' && !team && !add) return;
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
