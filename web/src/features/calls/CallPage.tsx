import { useQuery } from '@tanstack/react-query';
import { Link, useRouter } from '@tanstack/react-router';
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import { ApiError } from '@/api/client';
import { copyText } from '@/lib/clipboard';
import type { Call } from '@/api/schema';
import { ticoRoomQuery } from '@/conversation';
import { hasCallWindow, nativeCalls } from '@/desktop';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Popover } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { faultHides, PageMore, ReadFault } from '@/pagekinds';
import { CallBars, Dot, dot } from '@/tico/dot';
import { BarMore, ShareControl, Shared } from './CallMore';
import { CallSide, Transcript } from './CallSide';
import { running } from './model';
import { endsOnLeave, Face, hangUp, inCall, press, SMALL_WINDOW, useCards, useMe, useNameOf, useNow, useOut, useSmallWindow, useTicoBot, type InCall } from './parts';
import { PeoplePick } from './PeoplePick';
import { callItemsQuery, callQuery, itemKey, notesQuery } from './queries';
import { callState, forget, giveUp, isActive, levelOf, showRoutes, useCall, watchLevels, type CallState, type Phase } from './session';
import './threadCall.css';
import './calls.css';

export interface CallPageProps {
  /** The call's id: `/call/<room>`. */
  room: string;
}

// Leaving this page keeps the call: the bar takes over on every other page (CallBar). Only Leave, closing the window
// or joining another call hangs up. A call that is over, or never joined, is let go when its page goes; that waits a tick
// so a page that unmounts and mounts again at once (Strict Mode, a route reload) keeps what it showed.
let letGo: ReturnType<typeof setTimeout> | undefined;
function useLetGoOnLeave(room: string) {
  useEffect(() => {
    clearTimeout(letGo);
    return () => {
      letGo = setTimeout(() => {
        const s = callState();
        if (s.callId === room && !isActive(s)) forget();
      }, 0);
    };
  }, [room]);
}

/** Back where the person came from, the call going on in the bar. */
function useBack(): () => void {
  const router = useRouter();
  return () => (router.history.canGoBack() ? router.history.back() : void router.navigate({ to: '/' }));
}

/**
 * The call window. On a desk (the `call` arrangement): the stage, what is said, the controls, with CallSide in the side
 * sheet. On a phone's call card (calls.js phoneCall): the faces in a row, what is said, chat, transcript and people,
 * the controls. Nothing joins until the person presses Join.
 */
export function CallPage({ room }: CallPageProps) {
  const s = useCall();
  const phase: Phase = s.callId === room ? s.phase : 'idle';
  const on = phase === 'live' || phase === 'reconnecting';
  const call = useQuery(callQuery(room));
  const ticoRoom = useQuery(ticoRoomQuery).data;
  // the desktop app's small window (?window=1): one column, its own head; the main window, while the call is out there
  const small = useSmallWindow();
  const out = useOut(room) && !small;
  const cards = useCards() && !small;
  const back = useBack();
  const me = useMe();
  useLetGoOnLeave(room);
  const hidden = faultHides(call);
  const c = hidden ? undefined : call.data;
  useJoinInSmallWindow(small, room, c, phase);
  const ended = phase === 'ended' || (phase === 'idle' && c?.state === 'ended');
  const ticoBot = useTicoBot();
  // A call in Tico's own room. Tico's stage (the Dot) shows only while Tico is on it: taken out, the stage is the
  // people actually there; brought back, it is Tico's again.
  const inTicoRoom = !!c && !!ticoRoom && ticoRoom === c.thread_id;
  const isTico = inTicoRoom && !!ticoBot && c.bots.some((b) => (b.startsWith('bot:') ? b : `bot:${b}`) === ticoBot);
  const kind = small ? 'pane cw cw-small' : cards ? 'pane pc cw' : 'pane cw is-full';

  const lead = cards ? <IconButton icon="chevdown" label="Back to the app" onClick={back} /> : null;
  if (hidden) {
    // A first read of a missing or inaccessible address has its own empty state. A call read before can be retried.
    // The local session can still be stopped even when its call details are hidden.
    const status = call.error instanceof ApiError ? call.error.status : 0;
    return (
      <main className={kind}>
        {lead && <header className="cw-head">{lead}</header>}
        {!call.data && status === 404 ? (
          <Empty title="No such call" icon="call" />
        ) : !call.data && status === 403 ? (
          <Empty title="You don't have access to this call" icon="lock" />
        ) : (
          <ReadFault what="Call" reads={[call]} />
        )}
        {(on || phase === 'joining') && <Controls room={room} c={undefined} s={s} phase={phase} isTico={false} readRefused />}
      </main>
    );
  }

  const head = small ? (
    <Head c={c} live={on} lead={null}>
      {hasCallWindow() ? (
        <SmallWindowControls />
      ) : (
        // the small window's address opened in a plain browser tab: one quiet way to the call's own page
        <Link className="ib" to="/call/$room" params={{ room }} aria-label="Back to the app" title="Back to the app">
          <Icon name="expand" />
        </Link>
      )}
    </Head>
  ) : (
    <Head c={c} live={on && !out} lead={lead}>
      {/* the desktop app moves a call it is in to its own small window */}
      {on && !out && c?.provider !== 'google_meet' && hasCallWindow() && (
        <IconButton icon="shrink" label={SMALL_WINDOW} onClick={() => press('shell.openCallWindow', { id: room })} />
      )}
      <IconButton icon="link" label="Copy link" onClick={copyLink} />
      {/* an agent in, and End for whoever started it */}
      {on && !out && c?.provider !== 'google_meet' && <BarMore room={room} c={c} me={s.me ?? me} />}
    </Head>
  );
  if (out)
    return (
      <main className={kind} aria-label={c?.title || 'Call'} data-target={`page:/call/${room}`}>
        {head}
        <div className="win-stage">
          <Empty title="In the small window" icon="popout" />
        </div>
      </main>
    );
  return (
    <main className={kind} aria-label={c?.title || 'Call'} data-target={`page:/call/${room}`}>
      {head}
      {ended ? <Ended room={room} small={small} meeting={c?.meeting_id} /> : <Stage room={room} c={c} s={s} phase={phase} isTico={isTico} canAdd={!inTicoRoom} row={(cards || small) && !isTico} small={small} />}
      {(cards || small) && c && !ended && <CallSide room={room} />}
      {!ended && <Controls room={room} c={c} s={s} phase={phase} isTico={isTico} onBack={cards || small ? undefined : back} />}
    </main>
  );
}

/** The small window opens to move a call there: it joins at once, as the main window does when the call comes back. */
function useJoinInSmallWindow(small: boolean, room: string, c: Call | undefined, phase: Phase) {
  const tried = useRef<string | null>(null);
  // only the desktop app moves a call into the small window; its address in a browser tab waits for Join
  const go = small && hasCallWindow() && phase === 'idle' && c?.state === 'live' && c.provider !== 'google_meet';
  useEffect(() => {
    if (!go || tried.current === room) return;
    tried.current = room;
    void press('calls.join', { id: room });
  }, [go, room]);
}

/** The address without `?window=1` and the like: the call's own page, for anyone it is sent to. */
function copyLink() {
  void copyText(location.origin + location.pathname).then((ok) =>
    ok ? toast({ text: 'Link copied' }) : toast({ text: "Couldn't copy", kind: 'failed' }),
  );
}

function Head({ c, live, lead, children }: { c: Call | undefined; live: boolean; lead: ReactNode; children: ReactNode }) {
  const now = useNow(1000);
  const since = c ? (now.getTime() - new Date(c.started_at).getTime()) / 1000 : 0;
  return (
    <header className="cw-head">
      {lead}
      <div className="cw-t">
        <h1>{c?.title || 'Call'}</h1>
        {live && c && (
          <p className="cw-live">
            <i />
            Live
            <time>{running(since)}</time>
          </p>
        )}
      </div>
      <span className="grow" />
      {children}
    </header>
  );
}

/** The small window's own: keep it above other windows (it opens on top), copy the link, and back to the app. */
function SmallWindowControls() {
  const [onTop, setOnTop] = useState(true);
  const flip = () => {
    const next = !onTop;
    setOnTop(next);
    void press('calls.keepOnTop', { on: next }).then((ok) => ok || setOnTop(!next));
  };
  return (
    <>
      <PageMore>
        <MenuItem label="Keep on top" on={onTop} onSelect={flip} />
        <MenuItem label="Copy link" onSelect={copyLink} />
      </PageMore>
      <IconButton icon="expand" label="Back to the app" onClick={() => press('calls.backToApp', {})} />
    </>
  );
}

/** One way on from each thing that can go wrong. */
const TROUBLE: Partial<Record<Phase, { title: string; text?: string; icon: 'micoff' | 'offline'; act: string }>> = {
  'mic-refused': { title: 'Microphone blocked', text: 'Allow it for this site, then try again.', icon: 'micoff', act: 'Try again' },
  'no-mic': { title: 'No microphone found', icon: 'micoff', act: 'Try again' },
  reconnecting: { title: 'Reconnecting', icon: 'offline', act: 'Leave' },
  lost: { title: 'Call disconnected', icon: 'offline', act: 'Join again' },
};

function Stage({
  room,
  c,
  s,
  phase,
  isTico,
  canAdd,
  row,
  small,
}: {
  room: string;
  c: Call | undefined;
  s: CallState;
  phase: Phase;
  isTico: boolean;
  /** People can be rung in: not in Tico's own room, which nobody else reads. */
  canAdd: boolean;
  row: boolean;
  small: boolean;
}) {
  const live = phase === 'live';
  const nameOf = useNameOf();
  const me = useMe();
  const who = inCall(s, c, me);
  // Tico speaks through the call's one voice (session.ts `voice`).
  const ticoTalks = isTico && live && !!s.voice && s.speaking.includes(s.voice);
  const meTalks = live && !!s.me && !s.muted && s.speaking.includes(s.me);
  const voice = c?.voice?.bots[0]?.state;
  const add = live && canAdd && c ? <AddPeople room={room} row={row} /> : null;

  useEffect(() => {
    if (!isTico || !live) return undefined;
    if (ticoTalks && s.voice) return dot.set('speak', levelOf(s.voice));
    if (voice === 'thinking' || voice === 'making_voice') return dot.set('think');
    if (meTalks) return dot.set('listen');
    return undefined;
  }, [isTico, live, ticoTalks, s.voice, voice, meTalks]);

  const trouble = TROUBLE[phase];
  if (trouble)
    return (
      <div className="win-stage">
        <Empty title={trouble.title} text={trouble.text} icon={trouble.icon}>
          <Button onClick={() => (phase === 'reconnecting' ? press('calls.leave', {}) : press('calls.join', { id: room }))}>{trouble.act}</Button>
          {/* gone wrong before or after joining: a way out besides trying again */}
          {phase !== 'reconnecting' && <Button onClick={giveUp}>Leave</Button>}
        </Empty>
      </div>
    );

  const said = s.caption ?? captionOf(c);
  const saidBy = said && said.who === s.voice ? (who.find((x) => x.talks && x.id.startsWith('bot:'))?.id ?? '') : (said?.who ?? '');
  const say = (
    <div className="say" aria-live="polite">
      {live && said && (
        <p>
          {saidBy && <b>{nameOf(saidBy)}</b>}
          {said.text}
        </p>
      )}
    </div>
  );
  const isMe = (id: string) => id === s.me || (!live && id === me);

  // A screen or a Tico file on the stage: it takes the room, everyone small under it, Tico's call too. My own screen
  // shows here as soon as it goes out, before the call's stage says so.
  if (live && c && (c.stage || s.sharing))
    return (
      <>
        <Shared c={c} s={s} who={who} me={me} />
        {say}
      </>
    );

  if (isTico)
    return (
      <>
        <div className="win-stage is-tico">
          <div className="tc-big">
            {/* the small window takes the mock's smaller orb (calls.js tc-stage) */}
            <span className={small ? 'tc-orb' : 'tc-orb is-big'}>
              <Dot size={small ? 84 : 148} />
            </span>
            <span className="spk-lvl">
              <CallBars signal={ticoTalks && s.voice ? levelOf(s.voice) : null} gone={meTalks} />
            </span>
          </div>
        </div>
        {say}
      </>
    );

  if (row)
    return (
      <>
        <div className="cw-faces" role="list" aria-label="In the call">
          {who.map((x) => (
            <span key={x.id} className={x.talks ? 'pf is-speaking' : 'pf'} role="listitem">
              <Face actor={x.id} size={44} speaking={x.talks} muted={x.muted} />
              <span className="pf-lvl">{x.talks && <CallBars signal={x.level} />}</span>
              <span className="pf-name">{isMe(x.id) ? 'You' : nameOf(x.id)}</span>
            </span>
          ))}
          {add}
        </div>
        {say}
      </>
    );

  return (
    <>
      <div className="win-stage">
        <div className="tiles">
          {who.map((x: InCall) => (
            <div key={x.id} className={x.talks ? 'tile is-speaking' : 'tile'}>
              <Face actor={x.id} size={96} speaking={x.talks} />
              <span className="tile-foot">
                <span className="tile-name">{nameOf(x.id)}</span>
                {x.talks && <CallBars signal={x.level} />}
                {x.muted && <Icon name="micoff" className="tile-off" label="Muted" />}
                <span className="grow" />
                {isMe(x.id) && <span className="tile-word">You</span>}
              </span>
            </div>
          ))}
          {add}
        </div>
      </div>
      {say}
    </>
  );
}

/** The dashed face at the end (calls.js pfAdd, addTile): ring a person in, or bring an agent. */
function AddPeople({ room, row }: { room: string; row: boolean }) {
  const [open, setOpen] = useState(false);
  const [who, setWho] = useState<string[]>([]);
  const trigger = row ? (
    <button type="button" className="pf pf-add" role="listitem" aria-label="Add people or agents" title="Add people or agents">
      <span className="face-add" style={{ '--f': '44px' } as CSSProperties}>
        <Icon name="plus" />
      </span>
    </button>
  ) : (
    <button type="button" className="tile tile-add" aria-label="Add people or agents" title="Add people or agents">
      <span className="face-add" style={{ '--f': '64px' } as CSSProperties}>
        <Icon name="plus" />
      </span>
    </button>
  );
  return (
    <Popover
      className="pop call-pick"
      label="Add people or agents"
      open={open}
      onOpenChange={(o) => {
        setOpen(o);
        if (!o) setWho([]);
      }}
      trigger={trigger}
    >
      <PeoplePick value={who} onChange={setWho} autoFocus />
      <Button
        variant="primary"
        className="pop-go"
        disabled={!who.length}
        onClick={() => {
          setOpen(false);
          void press('calls.add', { id: room, with: who });
        }}
      >
        Add
      </Button>
    </Popover>
  );
}

/** An agent's words as the server writes them, when the room sends no transcript of its own. */
function captionOf(c: Call | undefined): { who: string; text: string } | null {
  const b = c?.voice?.bots.find((x) => x.caption);
  return b?.caption ? { who: `bot:${b.slug}`, text: b.caption } : null;
}

function Controls({ room, c, s, phase, isTico, onBack, readRefused = false }: { room: string; c: Call | undefined; s: CallState; phase: Phase; isTico: boolean; onBack?: () => void; readRefused?: boolean }) {
  const me = useMe();
  const on = phase === 'live' || phase === 'reconnecting';
  const meTalks = phase === 'live' && !!s.me && !s.muted && s.speaking.includes(s.me);
  // The iPhone app sends voice levels only while the call's controls are on screen.
  useEffect(() => {
    if (!on) return;
    watchLevels(true);
    return () => watchLevels(false);
  }, [on]);
  if (!on)
    return (
      <footer className="win-ctl">
        <span className="grow" />
        {/* joining can hang (the room, the microphone): it can always be called off */}
        {phase === 'joining' && <Button onClick={giveUp}>Cancel</Button>}
        {!readRefused && (phase === 'idle' || phase === 'joining') && (
          <Button variant="primary" className="cc-leave" icon="call" busy={phase === 'joining'} onClick={() => press('calls.join', { id: room })}>
            Join
          </Button>
        )}
      </footer>
    );
  const word = s.muted ? 'Unmute' : 'Mute';
  return (
    <footer className="win-ctl">
      <button
        type="button"
        className={meTalks ? 'cc is-talk' : 'cc'}
        aria-pressed={s.muted}
        aria-label={word}
        title={word}
        onClick={() => void press('calls.toggleMute', {})}
      >
        <Icon name={s.muted ? 'micoff' : 'mic'} />
        {meTalks && s.me && <CallBars signal={levelOf(s.me)} />}
        <span className="cc-l">{word}</span>
      </button>
      {nativeCalls() ? (
        // the iPhone's own route picker (speaker, AirPods, the car) in place of a microphone list
        <button type="button" className="cc" aria-label="Audio" title="Audio" onClick={showRoutes}>
          <Icon name="chevdown" className="flip" />
          <span className="cc-l">Audio</span>
        </button>
      ) : s.devices.length > 1 && (
        <Menu
          align="start"
          side="top"
          trigger={
            <button type="button" className="cc" aria-label="Microphone" title="Microphone">
              <Icon name="chevdown" className="flip" />
              <span className="cc-l">Microphone</span>
            </button>
          }
        >
          {s.devices.map((d) => (
            <MenuItem key={d.id} label={d.label} on={d.id === s.deviceId} onSelect={() => void press('calls.device', { id: d.id })} />
          ))}
        </Menu>
      )}
      {readRefused && s.sharing && (
        <Button onClick={() => void press('calls.stopShow', { id: room })}>Stop sharing</Button>
      )}
      {!readRefused && phase === 'live' && c?.provider !== 'google_meet' && <ShareControl room={room} c={c} s={s} me={me} />}
      {s.audioBlocked && (
        <button type="button" className="cc" aria-label="Play audio" title="Play audio" onClick={() => void press('calls.hear', {})}>
          <Icon name="play" />
          <span className="cc-l">Play audio</span>
        </button>
      )}
      <span className="grow" />
      {onBack && (
        <Button className="cw-back" icon="tobar" onClick={onBack}>
          {isTico ? 'Back to Tico' : 'Back to bar'}
        </Button>
      )}
      <Button variant="primary" className="cc-leave" onClick={() => void hangUp(s, c, me)}>
        {endsOnLeave(s, c, me) ? 'End call' : 'Leave'}
      </Button>
    </footer>
  );
}

/** After the call: what it was about and what came of it, once the notes are written. */
// The summary is written after the call; it is read again while pending, for a few minutes at most.
const NOTES_EVERY = 4000;
const NOTES_FOR = 3 * 60_000;

/** In the small window nothing here leaves the call's page: a link would draw the whole app in it. */
function Ended({ room, small, meeting }: { room: string; small: boolean; meeting: string | undefined }) {
  const [since] = useState(() => Date.now());
  const notes = useQuery({
    ...notesQuery(room),
    refetchInterval: ({ state }) =>
      state.data?.pending && Date.now() - since < NOTES_FOR && !faultHides({ isError: state.status === 'error', error: state.error, data: state.data })
        ? NOTES_EVERY
        : false,
  });
  const hideNotes = faultHides(notes);
  const n = hideNotes ? undefined : notes.data;
  // tasks made from items here, and items hidden: this browser's own (old call-window.ts cwMade)
  const done = useQuery(callItemsQuery(room)).data ?? {};
  const items = (n?.items ?? []).filter((it) => done[itemKey(it)] !== '');
  return (
    <div className="win-stage">
      <div className="mv-body">
        <div className="mv-col">
          <section className="mv-sec">
            <div className="mv-sec-head">
              <h2 className="sec-name">Call ended</h2>
            </div>
            {hideNotes && <ReadFault what="Call notes" reads={[notes]} inline />}
            {n?.pending && <p className="mv-notes">Writing the summary</p>}
            {n && n.summary.length > 0 && (
              <ul className="mv-list">
                {n.summary.map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
            )}
          </section>
          {items.length > 0 && (
            <section className="mv-sec">
              <div className="mv-sec-head">
                <h2 className="sec-name">Action items</h2>
              </div>
              <ul className="acts">
                {items.map((it) => {
                  const made = done[itemKey(it)];
                  const input = { id: room, owner: it.owner, title: it.title };
                  return (
                    <li key={itemKey(it)} className="act">
                      <Face actor={it.owner} size={22} />
                      <span className="act-text">{it.title}</span>
                      {made ? (
                        <>
                          {small ? (
                            <span />
                          ) : (
                            <Link to="/task/$task" params={{ task: made }} className="btn btn-sm btn-quiet">
                              <Icon name="tasks" />
                              Open task
                            </Link>
                          )}
                          <span />
                        </>
                      ) : (
                        <>
                          <Button className="btn-sm" onClick={() => press('calls.makeItemTask', input)}>
                            Create task
                          </Button>
                          <IconButton icon="close" label="Hide" size="sm" quiet onClick={() => press('calls.hideItem', input)} />
                        </>
                      )}
                    </li>
                  );
                })}
              </ul>
            </section>
          )}
          {n?.follow_ups && n.follow_ups.length > 0 && (
            <section className="mv-sec">
              <div className="mv-sec-head">
                <h2 className="sec-name">Tasks made</h2>
              </div>
              {n.follow_ups.map((f) =>
                small ? (
                  <span key={f.task_id} className="rail-row call-rail">
                    <Icon name="tasks" />
                    <span>{f.title}</span>
                  </span>
                ) : (
                  <Link key={f.task_id} to="/task/$task" params={{ task: f.task_id }} className="rail-row call-rail">
                    <Icon name="tasks" />
                    <span>{f.title}</span>
                  </Link>
                ),
              )}
            </section>
          )}
          {meeting && (
            <section className="mv-sec">
              <div className="mv-sec-head">
                <h2 className="sec-name">Transcript</h2>
              </div>
              <Transcript meeting={meeting} room={room} live={false} />
            </section>
          )}
          {!small && (
            <Link to="/calendar" search={{ view: 'list' }} className="btn">
              Calendar
            </Link>
          )}
        </div>
      </div>
    </div>
  );
}
