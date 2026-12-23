import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo } from 'react';
import { ticoRoomQuery } from '@/conversation/queries';
import { meQuery, useDirectory } from '@/data';
import { useSetupOwed } from '@/features/start/routing';
import { useNeedsYou, useThreadTasks } from '@/features/tasks/routing';
import { useShownThread } from '@/prefs';
import { pingsOf, useDesk, type Ping } from '@/shell';
import { useTicoPower } from './power';
import { asstThreadsQuery, NEW, shownThread, ThreadDock, useOpenThread, type Open } from './threads';

/** Whether Tico's chat is on: set up, turned on, its room read. Undefined until that is known. */
function useChatting(): boolean | undefined {
  const power = useTicoPower();
  const room = useQuery(ticoRoomQuery);
  const owed = useSetupOwed();
  if (owed || power?.available === false) return false;
  return room.isPending ? undefined : !!room.data;
}

/** The rail's upper half: Search, the Inbox and the person's threads with Tico (tico/threads Dock). Picking one shows
    it in the Assistant (`/`), whatever the stage held. Inbox opens the Inbox (lit while it is there). */
export function TicoDock() {
  const chatting = useChatting();
  const threads = useQuery({ ...asstThreadsQuery, enabled: !!chatting });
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
      list={threads.data ?? (chatting === false || threads.isError ? [] : undefined)}
      shown={shownThread(threads.data, open)}
      onOpen={onOpen}
      parked={!!desk?.parked}
      inbox={inbox}
      onInbox={() => void navigate({ to: '/inbox' })}
    />
  );
}

const NO_PINGS: ReadonlyMap<string, Ping> = new Map();

/** Who the thread open with Tico pings: the owners of the tasks it made (GET /api/v2/tasks?thread=), by their actor id
    as the directory names them, each with the strongest of their tasks (shell/desk/model.ts pingsOf). None for a new
    thread. The phone's faces under Tico's title (ThreadFaces) draw them. */
export function useThreadPings(): ReadonlyMap<string, Ping> {
  const chatting = useChatting();
  const me = useQuery(meQuery).data?.id;
  // the thread Tico shows (its sheet resolves it): none for one not started yet
  const pick = useShownThread();
  const thread = pick === NEW ? null : (pick ?? 'main');
  const read = useThreadTasks(thread, me, !!chatting);
  const needs = useNeedsYou();
  const tasks = thread ? read.data?.tasks : undefined;
  // one line per owner, by the id the directory knows them by (an agent's slug or its uuid), so the same pings are the
  // same text and nothing draws again
  const text = useDirectory((d) =>
    [...pingsOf(tasks ?? [], needs, me)]
      .map(([owner, ping]) => `${d.byId[owner]?.id ?? owner}\t${ping}`)
      .sort()
      .join('\n'),
  );
  return useMemo(() => (text ? new Map(text.split('\n').map((l) => l.split('\t') as [string, Ping])) : NO_PINGS), [text]);
}
