import * as z from 'zod/mini';
import { defineAction } from '@/actions';
import { undoItem } from './queries';

/* Changes' one move: a person's undo of an applied change. */

export const undoImprove = defineAction({
  id: 'improve.decide',
  title: 'Undo a change on Changes',
  kind: 'change',
  input: z.strictObject({ item: z.string().check(z.minLength(1), z.maxLength(100)), do: z.enum(['undo'] as const) }),
  run: (_ctx, input) => undoItem(input.item),
  did: () => 'Undone',
  target: (input) => ({ kind: 'improve-item', id: input.item }),
});
