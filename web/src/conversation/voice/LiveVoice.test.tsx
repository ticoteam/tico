import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { dot } from '@/tico/dot';
import { LiveBar, LiveButton } from './LiveVoice';

const room = { title: 'Tico', assistant: true, room: 'main', agent: 'bot:assistant' };
const renderLine = () => render(<><LiveBar busy={false} /><LiveButton {...room} /></>);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('releases even a late permission grant after End and never opens a session', async () => {
  const stop = vi.fn();
  const fetcher = vi.fn();
  let grant!: (mic: unknown) => void;
  const request = new Promise(resolve => { grant = resolve; });
  vi.stubGlobal('RTCPeerConnection', class {});
  vi.stubGlobal('fetch', fetcher);
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: () => request } });
  renderLine();
  fireEvent.click(screen.getByRole('button', { name: 'Call' }));
  fireEvent.click(screen.getByRole('button', { name: 'End' }));
  await act(async () => grant({ getTracks: () => [{ stop }] }));
  expect(stop).toHaveBeenCalledOnce();
  expect(fetcher).not.toHaveBeenCalled();
});

it('drops the pending microphone request on an iPhone company switch, even if permission arrives later', async () => {
  let switchAway!: () => void;
  let grant!: (mic: unknown) => void;
  const off = vi.fn();
  const stop = vi.fn();
  const fetcher = vi.fn();
  const capture = vi.fn(async (_on: boolean) => true);
  vi.stubGlobal('tico', {
    platform: 'ios',
    calls: { liveMicrophone: capture },
    companies: { onChange: (cb: (companies: unknown[]) => void) => {
      switchAway = () => cb([{ self: true, active: false }, { self: false, active: true }]);
      return off;
    } },
  });
  vi.stubGlobal('RTCPeerConnection', class {});
  vi.stubGlobal('fetch', fetcher);
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: () => new Promise(resolve => { grant = resolve; }) } });
  renderLine();
  fireEvent.click(screen.getByRole('button', { name: 'Call' }));
  await waitFor(() => expect(grant).toBeDefined());
  act(() => switchAway());
  expect(capture.mock.calls).toEqual([[true], [false]]);
  await act(async () => grant({ getTracks: () => [{ stop }] }));
  expect(off).toHaveBeenCalledOnce();
  expect(stop).toHaveBeenCalledOnce();
  expect(fetcher).not.toHaveBeenCalled();
});

it('handles the second events channel, mute and a meeting taking over the mic', async () => {
  const track = { enabled: true, stop: vi.fn() };
  const mic = { getTracks: () => [track], getAudioTracks: () => [track] };
  const outgoing = { label: 'events', readyState: 'open', send: vi.fn() };
  const incoming = { label: 'events', onmessage: (_: { data: string }) => {} };
  const close = vi.fn();
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: async () => mic } });
  vi.stubGlobal('Audio', class { pause() {} });
  vi.stubGlobal('RTCPeerConnection', class {
    ondatachannel = (_: { channel: typeof incoming }) => {};
    createDataChannel = () => outgoing;
    addTrack = vi.fn();
    createOffer = async () => ({ sdp: 'offer' });
    setLocalDescription = vi.fn();
    localDescription = { sdp: 'offer' };
    setRemoteDescription = () => this.ondatachannel({ channel: incoming });
    close = close;
  });
  vi.stubGlobal('fetch', async (url: string) => {
    if (url.includes('/needs-you')) return Response.json({ items: [] });
    if (url.includes(':webrtc')) return Response.json({ answer_sdp: 'answer' });
    return Response.json({ interaction: 'id', token: 'auth_tokens/test' });
  });
  const view = renderLine();
  const initial = incoming.onmessage;
  fireEvent.click(screen.getByRole('button', { name: 'Call' }));
  const caption = () => view.container.querySelector('.voice-copy span');
  expect(caption()).toBeNull();
  await waitFor(() => expect(incoming.onmessage).not.toBe(initial));
  act(() => incoming.onmessage({ data: '{"event_type":"interaction.connected"}' }));
  expect(caption()).toBeNull();
  expect(outgoing.send).toHaveBeenCalledOnce();
  expect(dot.snapshot().shape).toBe('listen');
  fireEvent.click(screen.getByRole('button', { name: 'Mute' }));
  expect(track.enabled).toBe(false);
  expect(dot.snapshot().shape).toBe('rest');
  fireEvent.click(screen.getByRole('button', { name: 'Unmute' }));
  expect(track.enabled).toBe(true);
  expect(dot.snapshot().shape).toBe('listen');
  act(() => {
    incoming.onmessage({ data: '{"event_type":"output.transcript.start","transcript_id":"reply","source":"model"}' });
    incoming.onmessage({ data: '{"event_type":"output.transcript.delta","transcript_id":"reply","text":"Good morning"}' });
  });
  expect(caption()?.textContent).toBe('Good morning');
  view.rerender(<LiveBar busy />);
  expect(dot.snapshot().shape).toBe('rest');
  expect(track.stop).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalledOnce();
});
