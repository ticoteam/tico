import { ApiError } from '@/api/client';
import { Empty } from '@/kit/Empty';
import { ReadFault, type FailedRead } from '@/pagekinds';

/** Whether there is no such chat for this reader: deleted, never there, or not theirs (the server says which to
    nobody). Reading it again would only say so again. */
export const chatGone = (error: unknown) => error instanceof ApiError && error.status === 404;

/** In place of a chat that did not read: that it is gone, or why it did not load. */
export function ChatFault({ what = 'This chat', read }: { what?: string; read: FailedRead }) {
  return chatGone(read.error) ? <Empty icon="alert" title={`${what} is gone`} /> : <ReadFault what={what} reads={[read]} />;
}
