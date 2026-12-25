import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useRef, type ReactNode } from 'react';
import type { OutboundAction } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { newId } from '@/lib/ids';
import { SkRows } from '@/pagekinds';
import { refreshDelivery, submitSocial } from './queries';
import { deliveryMessage, deliveryProblem, errorMessage, httpsUrl } from './values';

type Read = { isPending: boolean; isError: boolean; isFetching: boolean; isFetchNextPageError?: boolean; error: unknown; refetch: () => unknown };

export function ReadBody({ read, name, children }: { read: Read; name: string; children: ReactNode }) {
  // A failed later page keeps the ones already shown, also while they refresh; More offers the retry.
  if (read.isError && !read.isFetchNextPageError && !read.isFetching) return <Empty title={`Couldn’t load ${name}`} icon="alert" text={errorMessage(read.error)}>
    <Button onClick={() => { void read.refetch(); }}>Retry</Button>
  </Empty>;
  if (read.isPending) return <SkRows rows={3} />;
  return children;
}

export function Confirm({
  open, title, description, label, busy, error, onClose, onConfirm,
}: {
  open: boolean; title: string; description: string; label: string; busy: boolean; error: unknown;
  onClose: () => void; onConfirm: () => void;
}) {
  return <Dialog
    open={open}
    onOpenChange={(next) => { if (!next && !busy) onClose(); }}
    title={title}
    description={description}
    alert
    actions={<>
      <Button onClick={onClose} disabled={busy}>Keep</Button>
      <Button variant="primary" onClick={onConfirm} busy={busy}>{label}</Button>
    </>}
  >
    {error != null && <p role="alert">{errorMessage(error)}</p>}
  </Dialog>;
}

export function OutsideLink({ url, children }: { url: unknown; children: ReactNode }) {
  const href = httpsUrl(url);
  return href ? <a href={href} target="_blank" rel="noreferrer">{children}</a> : <span>{children}</span>;
}

export function DateTimeField({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return <label className="f">
    <span className="f-label">{label}</span>
    <input className="field is-wide" type="datetime-local" value={value} onChange={(event) => onChange(event.currentTarget.value)} />
  </label>;
}

type Submission = Omit<Parameters<typeof submitSocial>[0], 'occurrence_key'>;

export function useSocialSend() {
  const client = useQueryClient();
  const latest = useRef<{ body: string; key: string } | null>(null);
  return useMutation({
    mutationFn: (body: Submission) => {
      const frozen = JSON.stringify(body);
      // A lost response may have reached the gate. Retrying the same draft looks up the original action.
      if (latest.current?.body !== frozen) latest.current = { body: frozen, key: `ui-social:${newId()}` };
      return submitSocial({ ...body, occurrence_key: latest.current.key });
    },
    onSuccess: () => {
      latest.current = null;
      refreshDelivery(client);
    },
  });
}

export function DeliveryFeedback({ action, error }: { action?: OutboundAction; error: unknown }) {
  if (error != null) return <p role="alert">{errorMessage(error)}</p>;
  if (!action) return null;
  return <p role={deliveryProblem(action) ? 'alert' : 'status'}>{deliveryMessage(action)}</p>;
}

type Paged = { hasNextPage: boolean; isFetching: boolean; isFetchNextPageError: boolean; fetchNextPage: () => unknown };

export function More({ read }: { read: Paged }) {
  if (!read.hasNextPage) return null;
  // Busy during a refresh too: asking for a page then would cancel it and keep the stale ones.
  return <>
    {read.isFetchNextPageError && <p role="alert">Couldn’t load more.</p>}
    <Button busy={read.isFetching} onClick={() => { void read.fetchNextPage(); }}>{read.isFetchNextPageError ? 'Retry' : 'Load more'}</Button>
  </>;
}
