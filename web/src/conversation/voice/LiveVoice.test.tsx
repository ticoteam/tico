import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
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
  fireEvent.click(screen.getByRole('button', { name: 'Live' }));
  fireEvent.click(screen.getByRole('button', { name: 'End' }));
  await act(async () => grant({ getTracks: () => [{ stop }] }));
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
  fireEvent.click(screen.getByRole('button', { name: 'Live' }));
  await waitFor(() => expect(incoming.onmessage).not.toBe(initial));
  act(() => incoming.onmessage({ data: '{"event_type":"interaction.connected"}' }));
  expect(outgoing.send).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'Mute' }));
  expect(track.enabled).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Unmute' }));
  expect(track.enabled).toBe(true);
  view.rerender(<LiveBar busy />);
  expect(track.stop).toHaveBeenCalledOnce();
  expect(close).toHaveBeenCalledOnce();
});
