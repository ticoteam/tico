/** A file's answer to a read of its first bytes (backend/file_delivery.py): 206, with how much there is. */
export function ranged(body: string | Uint8Array<ArrayBuffer>): Response {
  const bytes = typeof body === 'string' ? new TextEncoder().encode(body) : body;
  return new Response(bytes, { status: 206, headers: { 'Content-Range': `bytes 0-${bytes.length - 1}/${bytes.length}` } });
}

/** Whether a request asks for part of a file. */
export const asksRange = (init?: RequestInit): boolean => new Headers(init?.headers).has('Range');
