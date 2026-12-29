import type { AssistantLive } from './schema';

/** Send the browser's offer directly to Google. No Tico cookies, referrer or team API key. */
export async function negotiate(session: AssistantLive, offer: string, signal: AbortSignal): Promise<string> {
  const url =
    'https://generativelanguage.googleapis.com/v1beta/interactions/' +
    encodeURIComponent(session.interaction) +
    ':webrtc?auth_token=' +
    encodeURIComponent(session.token);

  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ offer_sdp: offer }),
    signal,
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
  });
  if (!response.ok) throw Error();
  const { answer_sdp } = await response.json();
  return answer_sdp;
}
