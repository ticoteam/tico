import { createFileRoute, redirect } from '@tanstack/react-router';

/** Roadmap's old address opens Tasks; a task's requesters are in its Facts. The shell's words come along (a thread's
    chat beside it, an open task). */
export const Route = createFileRoute('/roadmap')({
  beforeLoad: ({ search }) => {
    const { requesters: _r, owner: _o, label: _l, turn: _t, asked: _a, due: _d, q: _q, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/tasks', search: shell as never, replace: true });
  },
  component: () => null,
});
