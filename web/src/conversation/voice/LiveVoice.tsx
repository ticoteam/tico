import { useEffect, useSyncExternalStore } from 'react';
import { onConnectionStatus } from '@/data';
import { desktop, nativeCalls } from '@/desktop';
import { Button } from '@/kit/Button';
import { IconButton } from '@/kit/IconButton';
import { toast } from '@/kit/Toast';
import { dot } from '@/tico/dot';
import type { Destination } from './work';

interface State {
  to: Destination;
  status: string;
  caption: string;
  muted: boolean;
  stop: (error?: string) => void;
  toggle: () => void;
}

let state: State | null = null;
const subscribers = new Set<() => void>();
const subscribe = (fn: () => void) => {
  subscribers.add(fn);
  return () => {
    subscribers.delete(fn);
  };
};
const current = () => state;
const useVoice = () => useSyncExternalStore(subscribe, current);
function publish(next: State | null) {
  state = next;
  for (const fn of subscribers) fn();
}

export function canUseLive() {
  const calls = nativeCalls();
  return (!calls || typeof calls.liveMicrophone === 'function') && typeof RTCPeerConnection !== 'undefined' && !!navigator.mediaDevices?.getUserMedia;
}

function microphoneProblem(error: unknown) {
  switch (error instanceof Error ? error.name : '') {
    case 'NotAllowedError':
    case 'SecurityError':
      return nativeCalls()
        ? 'Check microphone access for Tico in iPhone Settings and end any other call. Then try again.'
        : 'Allow microphone access for this site in your browser settings. Then try again.';
    case 'NotFoundError':
      return 'No microphone found. Connect one and try again.';
    case 'NotReadableError':
    case 'AbortError':
      return 'Microphone unavailable. End any other call and try again.';
    default:
      return 'Couldn’t start the microphone. Check your audio input and try again.';
  }
}

async function start(to: Destination) {
  if (state) return;
  const controller = new AbortController();
  const { signal } = controller;
  let mic: MediaStream | undefined;
  const patch = (next: Partial<State>) => {
    if (!signal.aborted && state) publish({ ...state, ...next });
  };
  const end = (error?: string) => {
    if (signal.aborted) return;
    controller.abort();
    mic?.getTracks().forEach((track) => track.stop());
    publish(null);
    if (error) toast({ text: error, kind: 'failed' });
  };
  const toggle = () => {
    const muted = !state?.muted;
    mic?.getAudioTracks().forEach((track) => {
      track.enabled = !muted;
    });
    patch({ muted });
  };
  void import('./liveVoice.css').catch(() => end('Couldn’t load live mode. Try again.'));
  publish({ to, status: 'Connecting…', caption: '', muted: false, stop: end, toggle });
  window.addEventListener('pagehide', () => end(), { signal });
  const off = onConnectionStatus((status) => {
    if (status === 'signed-out') end();
  });
  signal.addEventListener('abort', off, { once: true });
  try {
    // The iPhone app keeps inactive companies loaded. Their microphones must not stay live.
    const shell = desktop();
    const capture = shell?.calls?.liveMicrophone;
    if (shell && capture) {
      const offCompany = shell.companies.onChange((companies) => {
        if (!companies.some((c) => c.self && c.active && !c.signedOut)) end();
      });
      signal.addEventListener('abort', () => {
        offCompany();
        void capture(false).catch(() => {});
      }, { once: true });
      if (!(await capture(true))) return end('End the other call and try again.');
      if (signal.aborted) return;
    }
    mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    if (signal.aborted) {
      mic.getTracks().forEach((track) => track.stop());
      return;
    }
    if (!mic.getAudioTracks().length) return end('No microphone found. Connect one and try again.');
    for (const track of mic.getAudioTracks()) {
      track.enabled = !current()?.muted;
      track.onended = () => end('Microphone disconnected.');
    }
    const { connect } = await import('./connect');
    if (!signal.aborted)
      await connect(to, mic, signal, { status: (status) => patch({ status }), caption: (caption) => patch({ caption }), end });
  } catch (error) {
    end(mic ? 'Couldn’t connect to Gemini Live. Check the connection and server settings.' : microphoneProblem(error));
  }
}

export function LiveButton(to: Destination) {
  const live = useVoice();
  if (live || !canUseLive()) return null;
  return (
    <IconButton
      icon="call"
      label="Call"
      style={to.assistant ? undefined : { alignSelf: 'flex-end', margin: 'var(--s-2)' }}
      title={
        to.assistant
          ? 'Share microphone audio, recent chat and Needs you with Gemini Live'
          : 'Share microphone audio and recent chat with Gemini Live'
      }
      onClick={() => {
        void start(to);
      }}
    />
  );
}

export function LiveBar({ busy }: { busy: boolean }) {
  const live = useVoice();
  useEffect(() => () => current()?.stop(), []);
  useEffect(() => {
    if (busy) current()?.stop();
  }, [busy, live?.stop]);
  const assistant = !busy && live?.to.assistant;
  const listening = assistant && !live.muted && live.status === 'Listening';
  const working = assistant && live.status === 'Working…';
  useEffect(() => {
    if (listening) return dot.set('listen');
    if (working) return dot.set('active');
  }, [listening, working]);
  if (!live || busy) return null;
  return (
    <section className="call-top voice-line" aria-label="Live mode">
      <div className="voice-copy">
        <b>
          {live.to.title} · {live.muted ? 'Muted' : live.status}
        </b>
        {live.caption && <span title={live.caption}>{live.caption}</span>}
      </div>
      <IconButton icon={live.muted ? 'micoff' : 'mic'} label={live.muted ? 'Unmute' : 'Mute'} on={live.muted} onClick={live.toggle} />
      <Button className="btn-sm" icon="leave" onClick={() => live.stop()}>
        End
      </Button>
    </section>
  );
}
