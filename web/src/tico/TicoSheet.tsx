import { createPortal } from 'react-dom';
import { useQuery } from '@tanstack/react-query';
import { CatchBoundary, useLocation, type ErrorComponentProps } from '@tanstack/react-router';
import { Suspense, useEffect, useRef, useState } from 'react';
// the folded parts alone: the chat's code (its messages, Markdown and composer) loads with TicoChat
import { ChatBones } from '@/conversation/Bones';
import { ticoRoomQuery } from '@/conversation/queries';
import { TicoDot } from '@/conversation/TicoDot';
import { CHAIN_VISIBLE_TEXT, TAINTED_PRIVATE_TEXT, VisibilityChip } from '@/conversation/VisibilityChip';
import { meQuery } from '@/data';
import { flowQuery } from '@/features/tasks/routing';
import { AssistantCall } from '@/features/calls/exports';
import { reportError } from '@/features/support/routing';
import { useSetupOwed, useSetupTranscript, skippedSetupAI } from '@/features/start/routing';
import { Button } from '@/kit/Button';
import { Fault } from '@/kit/Fault';
import { useKeyboardHold } from '@/kit/KeyboardHold';
import { lazyRetry } from '@/kit/lazyRetry';
import { isComposing } from '@/lib/keyboard';
import { passing, useReadFault } from '@/live';
import { clearShownThread, publishShownThread } from '@/prefs';
// the open/close state alone, not the dialog: Tico's sheet only opens it
import { Sheet, SheetHead, TICO_MARK, fromPage, pageAt, useSheet } from '@/shell';
import { usePhoneCards } from '@/shell/phone';
import { canUseLive, LiveButton } from '@/conversation/voice/LiveVoice';
import { Dot, dot } from '@/tico/dot';
import { useFeedLines } from './feed';
import { useIntroLines } from './Intro';
import { ticoPowerQuery, useTicoPower } from './power';
import { asstThreadsQuery, iconOf, NEW, renameThread, setNewThreadTitle, setThreadSheet, shownThread, ThreadMenu, ThreadSheet, ThreadTile, useIconPicks, useNewThreadTitle, useOpenThread, useThreadSheet } from './threads';
import { ThreadFaces } from './ThreadFaces';
import { TicoOff } from './TicoOff';
import type * as TicoChatModuleNS from './TicoChat';

const SetupChat = lazyRetry(() => import('@/features/start/exports').then((m) => ({ default: m.SetupChat })));
type TicoChatModule = typeof TicoChatModuleNS;
let loadedChatModule: TicoChatModule | null = null;

/* Tico's sheet (system/shell.js ticoPane): the head with the Dot (search is the title bar's, ⌘K, and the phone's bar's),
   then Tico's own chat and its composer. The Dot follows Tico's runs in the room
   (Conversation sets it; TicoDot until the chat first opens). Tucked, the frame draws its edge with the Dot. While
   Tico is off, the sheet shows that in place of the chat, and the Dot is grey and hollow. Over its box, what to ask
   Tico about the open page (Chips). In the head, right after the name, an amber dot for each thing that waits on the
   person and a hollow ring for each task they asked for that someone else is on (five at most, then "+N"), one
   button that drops their list over the chat (AskStrip). Among the messages, what the server says of each day (feed.ts): a line for each of the
   first three tasks they asked for that finished, the rest in one group, the notices in another, a hold they can lift
   with Fix; housekeeping never shows. Every message reaches Tico, so its box has no @ list. Under a message that
   links one OK waiting on the person, that OK with its preview and Approve, given by their own press (OkCard). In the
   head, a call with Tico (AssistantCall). A page's first-visit intro is one more of Tico's messages (Intro.tsx useIntroLines).
   While the owner owes the first run, the sheet holds it in place of the chat (SetupChat: nothing runs before a plan is
   connected, so Tico's first lines are the app's own); once they finish, its lines stay above the chat for the page's
   life.
   Beside Main, the person's other threads with Tico (./threads): on a computer the desk's dock picks which one shows
   (TicoDock); on a phone a sheet of them comes up from the head's title or Tico's mark on the bar, and the faces of who
   the thread pings sit under the title (ThreadFaces). */
export function TicoSheet() {
  // another thread picked is drawn afresh: only the one that broke stays failed
  const [open] = useOpenThread();
  return (
    <CatchBoundary getResetKey={() => open ?? ''} errorComponent={SheetFailed}>
      <TicoSheetBody />
    </CatchBoundary>
  );
}

/** Tico's sheet that broke while drawing (one bad message, say) fails alone: the page and the menu stay, and Try
    again draws it afresh. The open thread is remembered across reloads and a phone picks threads inside the sheet, so
    a side thread that broke offers the way back to Main. */
function SheetFailed({ error, reset }: ErrorComponentProps) {
  const [open, setOpen] = useOpenThread();
  useEffect(() => reportError(error, { source: 'tico_sheet' }), [error]);
  return (
    <Sheet kind="tico" label="Tico">
      <div className="th-col">
        <SheetHead kind="tico" title="Tico" />
        <div className="chat-body">
          <div className="empty">
            <span aria-hidden="true">
              <Fault label="Could not load Tico" size={16} />
            </span>
            <p>Could not load Tico</p>
            <div className="q-row">
              <Button onClick={reset}>Try again</Button>
              {open !== null && <Button onClick={() => setOpen(null)}>Open Main</Button>}
            </div>
          </div>
        </div>
      </div>
    </Sheet>
  );
}

function TicoSheetBody() {
  const power = useTicoPower();
  const room = useQuery(ticoRoomQuery);
  // the power's own read state: one GET answers both, so one that failed fails both
  const powerRead = useQuery(ticoPowerQuery);
  // what the person is looking at: its page, and what is open there
  const [path, search] = useLocation({ select: (l) => `${l.pathname}\n${l.searchStr}` }).split('\n');
  // On a phone the bar draws Tico's one Dot: the head has none of its own.
  const phone = usePhoneCards();
  // Folded (its card down on a phone), the sheet stays mounted but draws nothing: its feed and its ask strip, each a
  // slow read of their own (Tico's feed, Needs you's whole list), wait until it opens.
  const sheet = useSheet();
  const shown = phone ? phone.card === 'tico' : sheet.state === 'open';
  // The chat itself (its timeline, a read of its own) waits for the first open too, and then stays: folded again, it
  // keeps its place, and opens again at once. Until it lands, TicoDot keeps the Dot and the conversation's stream live,
  // and a failed chunk load stays inside Tico's sheet with its own retry instead of taking down the shell.
  const [opened, setOpened] = useState(shown);
  if (shown && !opened) setOpened(true);
  const [chatMod, setChatMod] = useState<TicoChatModule | null>(() => loadedChatModule);
  const [chatFailed, setChatFailed] = useState(false);
  const [chatTry, setChatTry] = useState(0);
  const owed = useSetupOwed();
  const setupLines = useSetupTranscript();
  const me = useQuery(meQuery).data?.id;
  const chatting = !owed && power?.available !== false && !!room.data;
  useEffect(() => {
    if (!opened || !chatting || chatMod) return;
    let alive = true;
    import('./TicoChat').then(
      (mod) => {
        loadedChatModule = mod;
        if (alive) {
          setChatFailed(false);
          setChatMod(mod);
        }
      },
      () => {
        if (alive) setChatFailed(true);
      },
    );
    return () => {
      alive = false;
    };
  }, [opened, chatting, chatMod, chatTry]);
  const retryChat = () => {
    setChatFailed(false);
    setChatTry((n) => n + 1);
  };
  const feed = useFeedLines(chatting && shown);
  const intros = useIntroLines();
  const extra = [...setupLines, ...feed.extra, ...intros];
  // A failed read (most often a release's restart) says why, and is read again (both halves of it) once the stream is
  // back; only while its fault is what the sheet shows.
  const faulted = !owed && power?.available !== false && !room.data && room.isError;
  const retry = () => {
    void room.refetch();
    if (powerRead.isError) void powerRead.refetch();
  };
  const failed = faulted ? (powerRead.isError ? [room, powerRead] : [room]) : [];
  const fault = useReadFault('Tico', failed, room.isSuccess);
  // Try again only when reading again by itself would not fix it (a refusal, a stopped company)
  const stuck = failed.some((r) => !passing(r.error));
  // After Skip without an AI, reveal the workspace instead of the inactive Assistant.
  // Leave the menu or another chat alone if the owner already moved on while setup saved.
  const wasOwed = useRef(owed);
  useEffect(() => {
    if (wasOwed.current && !owed && phone?.card === 'tico' && skippedSetupAI(setupLines)) phone.tuck();
    wasOwed.current = owed;
  }, [owed, setupLines, phone]);
  // which of the person's threads with Tico shows: Main (the room) unless another is picked
  // read while the sheet is open; folded, it keeps what it had
  const sheetUp = useThreadSheet();
  const threads = useQuery({ ...asstThreadsQuery, enabled: chatting && (shown || sheetUp) });
  const [open, setOpen] = useOpenThread();
  const [picks] = useIconPicks();
  const newTitle = useNewThreadTitle();
  const [editingFor, setEditingFor] = useState<string | null>(null);
  // Dismiss on navigation, including leaving the phone layout.
  useEffect(() => () => setThreadSheet(false), [phone?.picker, path]);
  const list = threads.data ?? [];
  const pick = shownThread(threads.data, open);
  // Tasks' This thread and the Team column's lights follow the thread shown here (prefs/shown.ts)
  useEffect(() => publishShownThread(open, pick), [open, pick]);
  useEffect(() => clearShownThread, []);
  const thread = pick && pick !== NEW ? list.find((t) => t.id === pick) : undefined;
  const chatId = pick === NEW ? null : (pick ?? room.data);
  // The strip reads Needs you when shown. Keep observing its cached confirmations
  // for the current chat while folded, without fetching the list for the Dot.
  const waiting = useQuery({
    ...flowQuery,
    enabled: false,
    select: (flow) => chatting && !!chatId && !!flow.taskless?.some((it) => it.kind === 'tico_ok' && it.conversation_id === chatId),
  }).data;
  useEffect(() => {
    if (waiting) return dot.set('wait');
  }, [waiting]);
  const onMain = pick === null;
  const title = pick === NEW ? newTitle || 'New thread' : (thread?.title ?? 'Tico');
  const editKey = !phone && chatting ? (pick === NEW ? NEW : thread && !thread.main ? thread.id : null) : null;
  const editing = !!editKey && editingFor === editKey;
  const saveTitle = (next: string | null) => {
    setEditingFor(null);
    if (next === null) return;
    if (pick === NEW) setNewThreadTitle(next);
    else if (thread && next && next !== thread.title) void renameThread(thread.id, next);
  };
  const titleEl =
    phone && chatting ? (
      <ThreadMenu t={thread}>
        <button type="button" className="th-title" onClick={() => setThreadSheet(true)}>
          {title}
        </button>
      </ThreadMenu>
    ) : editing ? (
      <InlineThreadTitle key={editKey} value={pick === NEW ? newTitle : (thread?.title ?? '')} placeholder={pick === NEW ? 'New thread' : undefined} onSave={saveTitle} />
    ) : (
      // on a computer tapping a thread's name renames it in place; right click still opens its menu (icon, archive)
      <ThreadMenu t={thread}>
        {editKey ? (
          <button type="button" className="th-title is-editable" title="Click to rename" onClick={() => setEditingFor(editKey)}>
            {title}
          </button>
        ) : (
          <span className="th-title">{title}</span>
        )}
      </ThreadMenu>
    );
  // who may read what is said here: the thread's own, a new one's as a fresh room has it, Main's from Tico's info
  const seen = !chatting
    ? null
    : pick === NEW
      ? { label: CHAIN_VISIBLE_TEXT, tainted: false }
      : thread
        ? { label: thread.visibility_label ?? (thread.personal_tainted ? TAINTED_PRIVATE_TEXT : CHAIN_VISIBLE_TEXT), tainted: !!thread.personal_tainted }
        : { label: power?.visibility_label ?? (power?.personal_tainted ? TAINTED_PRIVATE_TEXT : CHAIN_VISIBLE_TEXT), tainted: !!power?.personal_tainted };
  const voice = chatting && power?.live_voice && chatId && canUseLive()
    ? <LiveButton room={chatId} agent={`bot:${power.bot}`} title={title} assistant />
    : null;
  return (
    <Sheet kind="tico" label="Tico">
      <div className="th-col">
        <SheetHead
          kind="tico"
          title={titleEl}
          sub={seen ? <VisibilityChip label={seen.label} tainted={seen.tainted} /> : undefined}
          lead={thread ? <ThreadTile icon={iconOf(thread, picks)} size={phone ? 26 : TICO_MARK} /> : phone ? undefined : <Dot size={TICO_MARK} />}
          status={chatting && me && shown && chatMod ? <chatMod.AskStrip me={me} room={room.data} /> : undefined}
        >
          {onMain && chatting && power?.bot && room.data
            ? <AssistantCall thread={room.data} bot={power.bot} voice={voice} />
            : voice}
        </SheetHead>
        {/* on a phone, who the thread pings, under its title: a face opens your chat with them over this card */}
        {phone && chatting && shown && <ThreadFaces />}
        {owed ? (
          <Suspense fallback={<ChatBones label="Loading setup" />}>
            <SetupChat />
          </Suspense>
        ) : power?.available === false ? (
          <TicoOff canTurnOn={power.can_turn_on} skippedAI={skippedSetupAI(setupLines)} />
        ) : room.data && !opened ? (
          <TicoDot id={room.data} />
        ) : room.data && chatMod && pick === NEW ? (
          <chatMod.NewThread from={fromPage(pageAt(path ?? '/', search))} />
        ) : room.data && chatMod && chatId ? (
          // the chat's code loads as the sheet first opens, the bones in its place meanwhile; kept after, folded or not.
          // Main carries the day's feed, the setup's lines and the page intros; another thread is its messages alone.
          <chatMod.TicoChat key={chatId} room={chatId} main={onMain} shown={shown} from={fromPage(pageAt(path ?? '/', search))} extra={onMain && extra.length ? extra : undefined} feed={onMain ? feed.lines : undefined} />
        ) : room.data && chatFailed ? (
          <>
            <TicoDot id={room.data} />
            <div className="chat-body">
              <div className="empty">
                <span aria-hidden="true">
                  <Fault label="Could not load Tico" size={16} />
                </span>
                <p>Could not load Tico</p>
                <div className="q-row">
                  <Button onClick={retryChat}>Try again</Button>
                </div>
              </div>
            </div>
          </>
        ) : room.data ? (
          <>
            <TicoDot id={room.data} />
            <ChatBones label="Loading Tico" />
          </>
        ) : fault ? (
          // The grey fault and why, then the one way out (the kit's empty-state row).
          <div className="chat-body">
            <div className="empty">
              {/* the line says it: the mark is drawn only */}
              <span aria-hidden="true">
                <Fault label={fault} size={16} />
              </span>
              <p>{fault}</p>
              {stuck && (
                <div className="q-row">
                  <Button onClick={retry}>Try again</Button>
                </div>
              )}
            </div>
          </div>
        ) : room.data === null ? (
          <div className="chat-body">
            <Fault label="Tico has no chat yet" />
          </div>
        ) : (
          <ChatBones label="Loading Tico" />
        )}
      </div>
      {phone?.picker && (chatting || sheetUp) && createPortal(
        <ThreadSheet
          up={sheetUp}
          list={list}
          shown={shown ? pick : undefined}
          onOpen={(next) => {
            setOpen(next);
            phone.raise('tico');
          }}
          onPage={phone.tuck}
          onChat={() => phone.raise('chat')}
        />,
        phone.picker,
      )}
    </Sheet>
  );
}

/** Inline title editor for an Assistant thread (or New thread before its first message). */
function InlineThreadTitle({ value, placeholder, onSave }: { value: string; placeholder?: string; onSave: (next: string | null) => void }) {
  const [draft, setDraft] = useState(value);
  const { hold, release } = useKeyboardHold();
  const done = useRef(false);
  const end = (next: string | null) => {
    if (done.current) return;
    done.current = true;
    onSave(next);
  };
  return (
    <input
      className="th-title-edit"
      aria-label="Thread name"
      placeholder={placeholder}
      maxLength={200}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onFocus={(e) => {
        release();
        e.currentTarget.select();
      }}
      onBlur={() => hold(() => end(draft.trim())) || end(draft.trim())}
      onKeyDown={(e) => {
        if (isComposing(e)) return;
        if (e.key === 'Enter') end(draft.trim());
        else if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          end(null);
        }
      }}
      autoFocus
    />
  );
}
