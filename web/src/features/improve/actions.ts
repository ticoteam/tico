import type { AnyRouter } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { defineAction } from '@/actions';
import { decideItem } from './queries';

/* Improve's moves: which node's inspector or the queue is open (in the address, so Back undoes it), and a person's
   accept, dismiss or undo of one item. */

const here = (router: AnyRouter, patch: Record<string, unknown>) =>
  router.navigate({ to: '/improve', search: (prev: Record<string, unknown>) => ({ ...(router.state.location.pathname === '/improve' ? prev : {}), ...patch }) as never });

export const openImprove = defineAction({
  id: 'improve.open',
  title: 'Open a node on Suggestions, or the queue of changes waiting',
  kind: 'view',
  input: z.strictObject({ node: z.optional(z.string().check(z.maxLength(200))), queue: z.optional(z.boolean()) }),
  run: ({ router }, { node, queue }) => here(router, { node: node || undefined, queue: queue ? true : undefined }),
  did: ({ queue }) => (queue ? 'Opened the changes waiting' : 'Opened Suggestions'),
  target: ({ node }) => (node ? { kind: 'improve-node', id: node } : null),
});

export const decideImprove = defineAction({
  id: 'improve.decide',
  title: 'Accept, dismiss or undo a change on Suggestions',
  kind: 'change',
  input: z.strictObject({ item: z.string().check(z.minLength(1), z.maxLength(100)), do: z.enum(['accept', 'dismiss', 'undo'] as const) }),
  run: (_ctx, input) => decideItem(input.item, input.do),
  did: (input) => (input.do === 'accept' ? 'Accepted' : input.do === 'dismiss' ? 'Dismissed' : 'Undone'),
  target: (input) => ({ kind: 'improve-item', id: input.item }),
});
