import { negotiate } from '@/api/liveVoice';
import { operation } from '@/api/client';
import { work, type Destination } from './work';

interface LiveEvent {
  event_type: string;
  status?: string;
  source?: string;
  transcript_id?: string;
  transcription_type?: string;
  text?: string;
  name?: string;
  call_id?: string;
  arguments?: { ids?: string[] };
}

export interface VoiceUI {
  status: (status: string) => void;
  caption: (caption: string) => void;
  end: (error?: string) => void;
}

/** The browser handles echo cancellation, jitter and interruption over the native WebRTC audio tracks.
    Only JSON events travel on the data channel. A draining connection reattaches to the same interaction. */
export async function connect(to: Destination, mic: MediaStream, signal: AbortSignal, ui: VoiceUI) {
  const audio = new Audio();
  audio.autoplay = true;
  let peer: RTCPeerConnection | undefined;
  let channel: RTCDataChannel | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let started = false;
  const sent = new Set<string>();
  const transcripts = new Map<string, { user: boolean; text: string }>();
  const pending: string[] = [];
  const fail = () => ui.end('Live mode disconnected. Start again to reconnect.');
  const send = (event: object) => {
    if (signal.aborted) return;
    const message = JSON.stringify(event);
    if (channel?.readyState === 'open') channel.send(message);
    else pending.push(message);
  };
  function flush() {
    if (channel?.readyState === 'open') for (const message of pending.splice(0)) channel.send(message);
  }
  const input = (text: string) => send({ event_type: 'input', content: [{ type: 'text', text }] });
  const tasks = work(to, signal, input);
  const release = () => {
    clearTimeout(timer);
    const old = peer;
    peer = undefined;
    channel = undefined;
    old?.close();
    audio.pause();
    audio.srcObject = null;
  };
  signal.addEventListener(
    'abort',
    () => {
      try {
        if (channel?.readyState === 'open') channel.send(JSON.stringify({ event_type: 'interaction.complete' }));
      } finally {
        release();
      }
    },
    { once: true },
  );
  timer = setTimeout(fail, 25000);
  const [session, opening] = await Promise.all([operation('POST /api/v2/assistant/live', {}, { signal, once: true }), tasks.opening()]);
  async function receive(e: LiveEvent) {
    const id = e.transcript_id;
    if (e.event_type === 'interaction.connected') {
      clearTimeout(timer);
      ui.status('Listening');
      flush();
      if (!started) input(opening);
      started = true;
    } else if (e.event_type === 'interaction.requires_reconnection') {
      tasks.interrupt();
      ui.status('Reconnecting…');
      release();
      await attach();
    } else if (e.event_type === 'error' || e.status === 'failed') fail();
    else if (e.event_type === 'interaction.completed' || e.event_type === 'interaction.cancelled') ui.end();
    else if (e.event_type === 'interaction.status_update' && e.status === 'idle') ui.status('Listening');
    else if (e.event_type === 'output.audio.start') tasks.audioStart();
    else if (e.event_type === 'output.audio.stop') tasks.audioStop();
    else if (e.event_type === 'output.interrupted') {
      tasks.interrupt();
      ui.status('Listening');
    } else if (id && e.event_type === 'output.transcript.start') {
      transcripts.set(id, { user: e.source === 'user', text: '' });
      ui.status(e.source === 'user' ? 'Listening' : 'Speaking');
    } else if (id && e.event_type === 'output.transcript.delta') {
      const line = transcripts.get(id);
      if (!line || !e.text) return;
      if (e.transcription_type !== 'interim') line.text += e.text;
      ui.caption((line.user ? 'You · ' : '') + (e.transcription_type === 'interim' ? e.text : line.text));
    } else if (id && e.event_type === 'output.transcript.stop') {
      const line = transcripts.get(id);
      if (line?.user) tasks.heard(line.text);
      transcripts.delete(id);
    } else if (e.event_type === 'function_call' && e.call_id && e.name && !sent.has(e.call_id)) {
      sent.add(e.call_id);
      ui.status('Working…');
      const reply = { event_type: 'function_result', name: e.name, call_id: e.call_id };
      try {
        const result = await tasks.call(e.name, e.arguments ?? {});
        send({ ...reply, result, is_error: 'error' in result });
      } catch {
        send({ ...reply, is_error: true, result: { error: 'Could not verify this action. Check Tico before retrying.' } });
      }
    }
  }

  async function attach() {
    if (signal.aborted) return;
    clearTimeout(timer);
    timer = setTimeout(fail, 20000);
    const pc = new RTCPeerConnection();
    peer = pc;
    // Google can open its own events channel for replies alongside our outgoing one.
    function listen(dc: RTCDataChannel) {
      if (dc.label !== 'events' || peer !== pc) return;
      dc.binaryType = 'arraybuffer';
      dc.onmessage = ({ data }) => {
        if (peer !== pc || signal.aborted) return;
        try {
          const event: LiveEvent = JSON.parse(typeof data === 'string' ? data : new TextDecoder().decode(data));
          void receive(event).catch(fail);
        } catch {
          fail();
        }
      };
      dc.onclose = () => {
        if (peer === pc) fail();
      };
    }
    pc.ondatachannel = ({ channel }) => listen(channel);
    channel = pc.createDataChannel('events');
    channel.onopen = flush;
    listen(channel);
    pc.onconnectionstatechange = () => {
      if (peer !== pc) return;
      if (pc.connectionState === 'failed') fail();
      if (pc.connectionState === 'disconnected') {
        clearTimeout(timer);
        timer = setTimeout(fail, 10000);
        ui.status('Reconnecting…');
      } else if (pc.connectionState === 'connected' && started) {
        clearTimeout(timer);
        ui.status('Listening');
      }
    };
    pc.ontrack = ({ track }) => {
      if (peer !== pc) return;
      audio.srcObject = new MediaStream([track]);
      void audio.play().catch(() => {
        if (peer === pc) ui.end('Allow audio playback and try again.');
      });
    };
    for (const track of mic.getAudioTracks()) pc.addTrack(track, mic);
    await pc.setLocalDescription(await pc.createOffer());
    const answer_sdp = await negotiate(session, pc.localDescription?.sdp ?? '', signal);
    if (peer === pc) await pc.setRemoteDescription({ type: 'answer', sdp: answer_sdp });
  }
  await attach();
}
