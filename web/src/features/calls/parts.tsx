import { useQuery } from '@tanstack/react-query';
import { useLocation } from '@tanstack/react-router';
import { useEffect, useState, type CSSProperties, type MouseEvent } from 'react';
import type { CalendarOccurrence, Call, GetConfigResponse } from '@/api/schema';
import { refusal, run } from '@/actions';
import { configQuery, meQuery, useActor, useDirectory, type Directory } from '@/data';
import { isCallWindow, useCallWindow } from '@/desktop';
import { Avatar, Faces, type AvatarSize } from '@/kit/Avatar';
import { Icon } from '@/kit/Icon';
import { toast } from '@/kit/Toast';
import { Dot } from '@/tico/dot';
import { joinOf } from './model';
import { ticoBotQuery } from './queries';
import { isActive, levelOf, useCall, type CallState } from './session';

/** The desktop app's control that moves the call out (the shell's `shell.openCallWindow`). */
export const SMALL_WINDOW = 'Open in a small window';

/** This page is the desktop app's small call window (`/call/<id>?window=1`). */
export const useSmallWindow = (): boolean => useLocation({ select: (l) => isCallWindow(l.pathname, l.searchStr) });

/** The desktop app's small window holds this call now: the main window shows "In the small window" (platforms.md 4.6). */
export function useOut(id: string): boolean {
  const w = useCallWindow();
  return w.open && w.id === id;
}

/** In this call here, or out in the small window: either way there is nothing to join. */
export function useInCall(id: string): boolean {
  const s = useCall();
  const out = useOut(id);
  return out || (s.callId === id && isActive(s));
}

/** Press an action as the person's click; say so when the server refuses it. */
export async function press(id: string, input: unknown): Promise<boolean> {
  const r = await run(id, input, { via: 'click' });
  if (!r.ok) toast(refusal(r, "Couldn't save"));
  return r.ok;
}

export const useMe = (): string | undefined => useQuery(meQuery).data?.id;

/** Where a call that went wrong waits on the person (a blocked or missing microphone, a dropped room): Leave stays. */
const OUT_OF_ROOM = new Set<CallState['phase']>(['mic-refused', 'no-mic', 'lost']);

/**
 * Hanging up when only agents are left with me on my own call ends it: nothing is left to keep going, so it ends at once
 * instead of waiting out the server's empty-room sweep. Anyone else's call, a Meet, or one with people: Leave. The same
 * holds when the call went wrong on my side before I hang up (OUT_OF_ROOM).
 */
export function endsOnLeave(s: CallState, c: Call | undefined, me: string | undefined): boolean {
  const mine = s.me ?? me;
  const here = s.phase === 'live' || OUT_OF_ROOM.has(s.phase);
  if (!c || !mine || s.callId !== c.id || !here || c.provider === 'google_meet' || c.connector !== mine) return false;
  // nobody else, as the room and as the server see it
  const people = s.others.length > 0 || c.participants.some((p) => p.in_call && p.actor !== mine);
  return c.bots.length > 0 && !people;
}

/** Leave, or End when {@link endsOnLeave}: this window hangs up first, then the call ends for its agents too. */
export async function hangUp(s: CallState, c: Call | undefined, me: string | undefined): Promise<void> {
  const end = !!c && endsOnLeave(s, c, me);
  await press('calls.leave', {});
  if (end && c) await press('calls.end', { id: c.id });
}

// The server sends its feature flags with config, outside the generated schema.
export function useTicoMeet() {
  const { data, isPending } = useQuery({
    ...configQuery,
    select: (config: GetConfigResponse & { features?: { tico_meet?: boolean } }) => config.features?.tico_meet,
  });
  return {
    available: data === true,
    isPending,
    reason: data === false ? 'Tico Meet is not set up on this server' : data !== true && !isPending ? 'Could not check call availability' : null,
  };
}

const bare = (actor: string) => actor.slice(actor.indexOf(':') + 1);
const kindOf = (actor: string) => (actor.startsWith('bot:') ? 'agent' : 'person');

const namesOf = (d: Directory) => Object.fromEntries(Object.entries(d.byId).map(([k, a]) => [k, a.name]));

/** Tico's own agent as an actor id (`bot:<slug>`), once known: on a call it is Tico. */
export const useTicoBot = (): string | null => useQuery(ticoBotQuery).data ?? null;

/** A name for any actor id: Tico for Tico's own agent, else the directory's. Only the names are read, so a status
    line does not redraw it. */
export function useNameOf(): (actor: string) => string {
  const names = useDirectory(namesOf);
  const tico = useTicoBot();
  return (actor) => (actor === tico ? 'Tico' : (names?.[actor] ?? bare(actor)));
}

/** On now: the call's level bars (the Dot's `.lvl`), standing still. */
export const LiveMark = () => (
  <span className="lvl is-on live-mark" role="img" aria-label="Live now">
    <i />
    <i />
    <i />
    <i />
  </span>
);

const AVATAR_SIZES: readonly AvatarSize[] = [16, 22, 28, 36];

/** Someone in a call at any size: a face, a still ring while they speak, a mark when muted (calls.css .face). */
export function Face({ actor, size, speaking, muted }: { actor: string; size: number; speaking?: boolean; muted?: boolean }) {
  const a = useActor(actor);
  const tico = useTicoBot() === actor;
  const style = { '--f': `${size}px`, '--x': `${size}px` } as CSSProperties;
  // a kit size draws the kit avatar with its own letter size; only an off-scale tile (44, 96) stretches a 36 (.av-x),
  // whose letters are the title size, too big for a 22 transcript face
  const kit = AVATAR_SIZES.find((s) => s === size);
  const av = kit ? { size: kit } : { size: 36 as const, className: 'av-x' };
  return (
    <span className={speaking ? 'face is-speaking' : 'face'} style={style}>
      {tico ? (
        // Tico's own agent wears Tico's face, the Dot, as it does in Tico's chat (conversation Face)
        <Avatar kind="agent" name="Tico" {...av} dot={<Dot size={Math.round(size * 0.86)} still />} />
      ) : (
        <Avatar kind={a?.kind ?? kindOf(actor)} name={a?.name ?? bare(actor)} hue={a?.hue} {...av} />
      )}
      {muted && (
        <i className="face-muted" aria-label="Muted">
          <Icon name="micoff" />
        </i>
      )}
    </span>
  );
}

/** The faces of who is asked, from the directory; an outside guest is their email's initials. */
export function Who({ refs, size = 22, max = 4 }: { refs: readonly string[]; size?: AvatarSize; max?: number }) {
  const found = useDirectory((d) => refs.map((r) => d.byId[r]));
  if (!refs.length) return null;
  const people = refs.map((r, i) => {
    const a = found?.[i];
    return { kind: a?.kind ?? kindOf(r), name: a?.name ?? (r.includes('@') ? r : bare(r)), hue: a?.hue };
  });
  return <Faces people={people} size={size} max={max} />;
}

/** Attendee refs as the calendar sends them: an actor id, or an outside email. */
export function refsOf(attendees: readonly unknown[]): string[] {
  return attendees
    .map((x) => {
      if (typeof x === 'string') return x;
      const o = (x ?? {}) as { ref?: unknown; email?: unknown };
      return typeof o.ref === 'string' ? o.ref : typeof o.email === 'string' ? o.email : '';
    })
    .filter(Boolean);
}

/** The time now, read again every `ms`. */
export function useNow(ms: number): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

/** Join from a press: a Tico call through its action, another app's link in a new tab. */
export function joinNow(o: CalendarOccurrence, e?: MouseEvent): boolean {
  const way = joinOf(o);
  if (!way) return false;
  e?.preventDefault();
  e?.stopPropagation();
  if ('call' in way) void press('calls.join', { id: way.call });
  else window.open(way.url, '_blank', 'noopener');
  return true;
}

/** A phone's cards: the call is one card, the bar is small. */
export { useCards } from '@/kit/Popover';

/** Someone on a call as the faces draw them. `level` is their voice now, while they talk. */
export interface InCall {
  id: string;
  talks: boolean;
  muted: boolean;
  level: (() => number) | null;
}

/**
 * Who is on the call: in the room, the people LiveKit names, and the call's agents, who speak through its one voice
 * (session.ts `voice`); before the room, the people the call says are in it.
 */
export function inCall(s: CallState, c: Call | undefined, me: string | undefined): InCall[] {
  const live = s.phase === 'live' && s.callId === c?.id;
  const people = live ? [s.me ?? me ?? '', ...s.others] : (c?.participants ?? []).filter((p) => p.in_call).map((p) => p.actor);
  const agents = (c?.bots ?? []).map((b) => (b.startsWith('bot:') ? b : `bot:${b}`));
  const voiceTalks = live && !!s.voice && s.speaking.includes(s.voice);
  // The voice is the agents': the one the server says is speaking, else the only one.
  const said = c?.voice?.bots.find((b) => b.state === 'speaking')?.slug;
  const talker = voiceTalks ? (said ? `bot:${said}` : agents.length === 1 ? agents[0] : null) : null;
  const out: InCall[] = [];
  for (const id of [...people, ...agents]) {
    if (!id || out.some((x) => x.id === id)) continue;
    const agent = id.startsWith('bot:');
    const talks = agent ? id === talker : live && s.speaking.includes(id) && !(id === s.me && s.muted);
    const muted = live && !agent && (id === s.me ? s.muted : s.mutedIds.includes(id));
    out.push({ id, talks, muted, level: talks ? levelOf(agent ? (s.voice as string) : id) : null });
  }
  return out;
}
