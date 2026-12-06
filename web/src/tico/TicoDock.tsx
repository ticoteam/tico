import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo } from 'react';
import { ticoRoomQuery } from '@/conversation/queries';
import { meQuery, useDirectory } from '@/data';
import { useInboxAsker } from '@/features/inbox/routing';
import { useSetupOwed } from '@/features/start/routing';
import { useNeedsYou, useThreadTasks } from '@/features/tasks/routing';
import { useShownThread } from '@/prefs';
import { pingsOf, useDesk, type Ping } from '@/shell';
import { useTicoPower } from './power';
import { asstThreadsQuery, NEW, shownThread, ThreadDock, useOpenThread, type Open } from './threads';

/** Whether Tico's chat is on: set up, turned on, its room read. */
function useChatting(): boolean {
  const power = useTicoPower();
  const room = useQuery(ticoRoomQuery);
  const owed = useSetupOwed();
  return !owed && power?.available !== false && !!room.data;
}

/** The desk's first column: the person's threads with Tico (tico/threads Dock). Picking one shows it in Tico's place,
    bringing Tico back when a page or a teammate's chat stands there; the thread then shown keeps a grey ring. Inbox
    makes the Inbox the mode, and again (or Main, or a thread) leaves it. */
export function TicoDock() {
  const chatting = useChatting();
  const threads = useQuery({ ...asstThreadsQuery, enabled: chatting });
  const [open, setOpen] = useOpenThread();
  const desk = useDesk();
  const navigate = useNavigate();
  const inbox = !!desk?.inbox;
  const onOpen = (o: Open) => {
    setOpen(o);
    desk?.home();
  };
  return (
    <ThreadDock
      list={threads.data ?? []}
      shown={shownThread(threads.data, open)}
      onOpen={onOpen}
      parked={!!desk?.parked && !inbox}
      inbox={inbox}
      onInbox={() => (inbox ? desk?.home() : void navigate({ to: '/inbox' }))}
    />
  );
}

const NO_PINGS: ReadonlyMap<string, Ping> = new Map();

/** Who the thread open with Tico pings: the owners of the tasks it made (GET /api/v2/tasks?thread=), by their actor id
    as the directory names them, each with the strongest of their tasks (shell/desk/model.ts pingsOf). None for a new
    thread. While the Inbox is the desk's mode, the one who asks on its card, waiting on you. */
export function useThreadPings(): ReadonlyMap<string, Ping> {
  const thread = useOpenThreadPings();
  const inbox = !!useDesk()?.inbox;
  const asker = useInboxAsker();
  const id = useDirectory((d) => (asker ? (d.byId[asker]?.id ?? asker) : null));
  return useMemo(() => (!inbox ? thread : id ? new Map([[id, 'ask' as const]]) : NO_PINGS), [inbox, thread, id]);
}

function useOpenThreadPings(): ReadonlyMap<string, Ping> {
  const chatting = useChatting();
  const me = useQuery(meQuery).data?.id;
  // the thread Tico shows (its sheet resolves it): none for one not started yet
  const pick = useShownThread();
  const thread = pick === NEW ? null : (pick ?? 'main');
  const read = useThreadTasks(thread, me, chatting);
  const needs = useNeedsYou();
  const tasks = thread ? read.data?.tasks : undefined;
  // one line per owner, by the id the directory knows them by (an agent's slug or its uuid), so the same pings are the
  // same text and nothing draws again
  const text = useDirectory((d) =>
    [...pingsOf(tasks ?? [], needs)]
      .map(([owner, ping]) => `${d.byId[owner]?.id ?? owner}\t${ping}`)
      .sort()
      .join('\n'),
  );
  return useMemo(() => (text ? new Map(text.split('\n').map((l) => l.split('\t') as [string, Ping])) : NO_PINGS), [text]);
}
