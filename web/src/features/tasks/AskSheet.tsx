import { useQuery } from '@tanstack/react-query';
import { useLocation, useNavigate } from '@tanstack/react-router';
import { useCallback, useEffect, useState, type MouseEvent } from 'react';
import { useActor } from '@/data';
import { RequestCard, requestFrom, requestTitle } from '@/features/task/exports';
import { Ago } from '@/kit/Ago';
import { Dialog } from '@/kit/Dialog';
import { FlowMark } from '@/kit/FlowMark';
import { TaskRow } from '@/kit/Row';
import { Swipe, type SwipeSide } from '@/kit/Swipe';
import { Face } from './parts';
import { flowQuery, type FlowRequest } from './queries';

/* An ask with no task to open (an access request, a key, a key proposal, a paused agent: FlowRequest) is one For you
   row that opens a small sheet over For you, never a page (paradigms P5). The sheet is the address's `?ask=<item id>`,
   so a link to the ask opens it over For you, Back closes it, and closing it leaves the list where it was scrolled. */

/** The address that opens an ask's sheet over For you. */
export const askHref = (id: string) => `/tasks?ask=${encodeURIComponent(id)}`;

const since = (it: FlowRequest) => it.since || new Date().toISOString();

/** Opens and closes an ask's sheet through the address; the list stays where it was scrolled either way. Opening is a
    step Back undoes; closing replaces it. */
function useAskAddress() {
  const navigate = useNavigate();
  return useCallback(
    (ask: string | undefined) =>
      // `ask` is For you's own word, which the root's typed search does not list
      navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, ask }), replace: !ask, resetScroll: false } as never),
    [navigate],
  );
}

/** The ask the address names (`?ask=`) while For you holds it, and the way to close its sheet; `on` while For you
    shows. An ask the list does not hold lets the address go only once a read of Needs you made since this page opened
    has landed, nothing is being read and it is still missing (answered here or elsewhere, or a link to one no longer
    waiting): a read kept from before, or one still on its way, may simply not have it yet. A kept read is read again
    for it. */
export function useAskSheet(on: boolean) {
  const read = useQuery({ ...flowQuery, enabled: on });
  const named = useLocation({ select: (l) => (l.search as { ask?: unknown }).ask });
  const id = on && typeof named === 'string' && named ? named : undefined;
  const it = id ? read.data?.requests?.find((r) => r.id === id) : undefined;
  const go = useAskAddress();
  const missing = !!id && !it && read.isSuccess && !read.isFetching && !read.isStale;
  const gone = missing && read.isFetchedAfterMount;
  const { refetch } = read;
  useEffect(() => {
    if (gone) void go(undefined);
    else if (missing) void refetch();
  }, [gone, missing, go, refetch]);
  return { it, close: () => void go(undefined) };
}

/** An ask's row in For you: what it asks, who asks, how long it has waited. A plain click opens its sheet over For you;
    its address opens the same sheet from anywhere (a new tab, a copied link). */
export function AskRow({ it, snooze }: { it: FlowRequest; snooze?: SwipeSide }) {
  const go = useAskAddress();
  const open = (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    void go(it.id);
  };
  const row = (
    <TaskRow
      title={requestTitle(it)}
      href={askHref(it.id)}
      target={`request:${it.id}`}
      mark={<FlowMark />}
      avatar={<Face actor={requestFrom(it)} />}
      at={since(it)}
      onClick={open}
      aria-haspopup="dialog"
    />
  );
  // For you swipes it left to snooze, when the person may (swipe.tsx snoozeSide)
  return <div className="flow-row">{snooze ? <Swipe left={snooze}>{row}</Swipe> : row}</div>;
}

/** The sheet: who asks and when on one line, what they want as its title, then the ask's own body and buttons
    (RequestCard's sheet), each busy until the server has taken it. The last ask shown stays drawn while it closes. */
export function AskSheet({ it, onClose }: { it: FlowRequest | undefined; onClose: () => void }) {
  const [kept, setKept] = useState(it);
  if (it && it !== kept) setKept(it);
  const shown = it ?? kept;
  const from = shown ? requestFrom(shown) : null;
  const who = useActor(from);
  if (!shown) return null;
  return (
    <Dialog
      open={!!it}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      className="ask-sheet"
      lead={
        <p className="ask-sheet-who">
          <Face actor={from} />
          {who?.name && (
            <>
              <span>{who.name}</span>
              <span aria-hidden="true">·</span>
            </>
          )}
          <Ago at={since(shown)} />
        </p>
      }
      title={requestTitle(shown)}
    >
      <RequestCard key={shown.id} it={shown} sheet />
    </Dialog>
  );
}
