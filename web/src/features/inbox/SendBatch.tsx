import { useQueries } from '@tanstack/react-query';
import { useMemo, useState } from 'react';
import { ApiError, operation } from '@/api/client';
import type { EmailSendDetail } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib/ids';
import { rereadInbox, type InboxItem } from './queries';
import { nativeHref } from './triage';

export const SEND_BATCH_MAX = 50;

/** True when a Main Inbox item is a plain, unpinned outbound email approval ask eligible for batch review. */
export function isSendAsk(item: InboxItem): boolean {
  return (
    item.lane === 'tasks' &&
    item.kind === 'ask' &&
    item.line === 'Send this email?' &&
    item.title.startsWith('Send: ') &&
    !!item.task_id &&
    !!item.requirement_id &&
    !item.pinned &&
    !item.side
  );
}

const isTestSendAsk = (item: InboxItem) => /^Send: \[test(?:[ -]\d+)?\]/i.test(item.title);

function batchHeading(batch: readonly InboxItem[]): string {
  return batch.every(isTestSendAsk) ? `Review ${batch.length} emails labeled [TEST]` : `Send ${batch.length} emails?`;
}

/** Keep emails labeled as tests separate. Each group keeps its first item's position and identity. */
export function collapseSendAsks(items: readonly InboxItem[]): { items: InboxItem[]; batches: InboxItem[][] } {
  const tests: InboxItem[] = [];
  const regular: InboxItem[] = [];
  for (const item of items) {
    if (!isSendAsk(item)) continue;
    const group = isTestSendAsk(item) ? tests : regular;
    if (group.length < SEND_BATCH_MAX) group.push(item);
  }
  const batches = [regular, tests].filter((batch) => batch.length >= 2);
  const anchors = new Map(batches.map((batch) => [batch[0]!.item_ref, batchHeading(batch)] as const));
  const hidden = new Set(batches.flatMap((batch) => batch.slice(1).map((i) => i.item_ref)));
  const collapsed: InboxItem[] = [];
  for (const item of items) {
    if (hidden.has(item.item_ref)) continue;
    const title = anchors.get(item.item_ref);
    collapsed.push(title ? { ...item, title } : item);
  }
  return { items: collapsed, batches };
}

interface LoadedEmailPreview {
  standing: string;
  subject: string;
  shownHash: string | null;
  detail: EmailSendDetail | null;
}

async function fetchEmailPreview(rid: string, signal: AbortSignal): Promise<LoadedEmailPreview> {
  const ok = await operation('GET /api/v2/oks/{requirement_id}', { path: { requirement_id: rid } }, { signal });
  if (ok.standing !== 'waiting' || !ok.subject.startsWith('email_send:')) {
    return { standing: ok.standing, subject: ok.subject, shownHash: ok.shown_hash, detail: null };
  }
  const sid = ok.subject.slice('email_send:'.length);
  const detail = await operation('GET /api/v2/email/sends/{sid}', { path: { sid } }, { signal });
  return {
    standing: ok.standing,
    subject: ok.subject,
    shownHash: detail.shown_hash,
    detail,
  };
}

function parseTitle(title: string): { subject: string; to: string } {
  const stripped = title.startsWith('Send: ') ? title.slice(6) : title;
  const arrow = stripped.lastIndexOf(' → ');
  if (arrow === -1) return { subject: stripped, to: '' };
  return { subject: stripped.slice(0, arrow), to: stripped.slice(arrow + 3) };
}

/** Bundled card for reviewing and approving multiple outbound email asks in one place.
    Previews are loaded lazily ONLY when the user expands a row (so no write-transaction audit records
    are fabricated on mount), and selection is strictly opt-in over loaded, `preview_complete` emails. */
export function SendBatchCard({
  batch,
  canSkip = true,
  onApproved,
  onExpand,
  onStep,
}: {
  batch: readonly InboxItem[];
  canSkip?: boolean;
  onApproved?: (approvedRefs: readonly string[]) => void;
  onExpand: () => void;
  onStep: (by: 1 | -1) => void;
}) {
  const [opened, setOpened] = useState<ReadonlySet<string>>(() => new Set());
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set());
  const [errors, setErrors] = useState<Readonly<Record<string, string>>>({});
  const [submitting, setSubmitting] = useState(false);
  const testBatch = batch.length > 0 && batch.every(isTestSendAsk);
  const heading = batchHeading(batch);

  const previews = useQueries({
    queries: batch.map((item) => ({
      queryKey: ['send-batch-preview', item.requirement_id] as const,
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchEmailPreview(item.requirement_id!, signal),
      enabled: opened.has(item.item_ref),
      staleTime: 60_000,
      retry: false,
    })),
  });

  const rows = useMemo(
    () =>
      batch.map((item, idx) => {
        const isOpened = opened.has(item.item_ref);
        const isExpanded = expanded.has(item.item_ref);
        const q = previews[idx];
        const data = isOpened ? q?.data : undefined;
        const detail = data?.detail ?? null;
        const ready =
          !!data &&
          data.standing === 'waiting' &&
          data.subject.startsWith('email_send:') &&
          !!data.shownHash &&
          !!detail &&
          detail.preview_complete;
        const fallback = parseTitle(item.title);
        const subject = detail?.send.subject || fallback.subject;
        const status = !isOpened
          ? 'Preview to select'
          : q?.isPending
            ? 'Loading…'
            : q?.isError
              ? 'Unavailable'
              : data && data.standing !== 'waiting'
                ? 'Already answered'
                : detail && !detail.preview_complete
                  ? 'Incomplete preview — open task'
                  : !ready
                    ? 'Open to review'
                    : null;
        return {
          item,
          isOpened,
          isExpanded,
          ready,
          shownHash: ready ? data.shownHash : null,
          subject,
          hintTo: fallback.to,
          detail,
          status,
          error: errors[item.item_ref] ?? null,
        };
      }),
    [batch, opened, expanded, previews, errors],
  );

  const readyRows = rows.filter((r) => r.ready);
  const selectedRows = readyRows.filter((r) => selected.has(r.item.item_ref));
  const allPicked = readyRows.length > 0 && selectedRows.length === readyRows.length;

  const toggleExpand = (ref: string, idx: number) => {
    const opening = !expanded.has(ref);
    if (opening && opened.has(ref) && previews[idx]?.isError) {
      void previews[idx]?.refetch();
    }
    setOpened((prev) => (prev.has(ref) ? prev : new Set(prev).add(ref)));
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(ref)) next.delete(ref);
      else next.add(ref);
      return next;
    });
  };

  const toggleSelect = (ref: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(ref)) next.delete(ref);
      else next.add(ref);
      return next;
    });
  };

  const approveSelected = async () => {
    if (submitting || selectedRows.length === 0) return;
    setSubmitting(true);
    const nextErrors: Record<string, string> = {};
    const succeeded: string[] = [];
    try {
      for (const row of selectedRows) {
        try {
          await operation(
            'POST /api/v2/tasks/{tid}/asks/{requirement_id}/ok',
            {
              path: { tid: row.item.task_id!, requirement_id: row.item.requirement_id! },
              body: { shown_hash: row.shownHash! },
            },
            { idempotencyKey: newId() },
          );
          succeeded.push(row.item.item_ref);
        } catch (err) {
          nextErrors[row.item.item_ref] = err instanceof ApiError ? err.message : 'Failed to approve';
        }
      }
      if (succeeded.length > 0) {
        const doneSet = new Set(succeeded);
        setSelected((prev) => new Set([...prev].filter((r) => !doneSet.has(r))));
      }
      setErrors(nextErrors);
      const failCount = selectedRows.length - succeeded.length;
      if (failCount === 0) {
        toast({ text: succeeded.length === 1 ? 'Approved 1 email' : `Approved ${succeeded.length} emails` });
      } else {
        toast({ text: `Approved ${succeeded.length} of ${selectedRows.length}; ${failCount} failed`, kind: 'failed' });
      }
      if (succeeded.length > 0) {
        onApproved?.(succeeded);
        await rereadInbox();
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <article className="ibx-card ibx-batch" aria-label={testBatch ? heading : `Send ${batch.length} emails batch`}>
      <header className="ibx-batch-head">
        <h2 className="ibx-title">{heading}</h2>
        <div className="ibx-batch-tools">
          {!testBatch && (
            <Button
              variant="quiet"
              onClick={() => setSelected(new Set(allPicked ? [] : readyRows.map((r) => r.item.item_ref)))}
              disabled={submitting || readyRows.length === 0}
            >
              {allPicked ? 'Select none' : 'Select previewed'}
            </Button>
          )}
          <Button variant="quiet" onClick={onExpand} disabled={submitting} data-testid="inbox-batch-open-individually">
            Open individually
          </Button>
        </div>
      </header>
      <ul className="ibx-batch-list">
        {rows.map((row, idx) => {
          const checked = row.ready && selected.has(row.item.item_ref);
          const href = nativeHref(row.item);
          return (
            <li key={row.item.item_ref} className="ibx-batch-row">
              <div className="ibx-batch-row-top">
                <Checkbox
                  label={<span className="sr-only">{`Select ${row.subject}`}</span>}
                  checked={checked}
                  disabled={!row.ready || submitting}
                  onCheckedChange={() => toggleSelect(row.item.item_ref)}
                />
                <button type="button" className="ibx-batch-toggle" onClick={() => toggleExpand(row.item.item_ref, idx)}>
                  <span className="ibx-batch-subj">{row.subject}</span>
                  <span className="ibx-batch-meta">
                    {!row.detail && row.hintTo && <span>{row.hintTo}</span>}
                    {row.detail && row.detail.to.length > 0 && <span>To: {row.detail.to.join(', ')}</span>}
                    {row.detail && row.detail.cc.length > 0 && <span>Cc: {row.detail.cc.join(', ')}</span>}
                    {row.detail && row.detail.bcc.length > 0 && <span>Bcc: {row.detail.bcc.join(', ')}</span>}
                    {row.detail?.send.mailbox && <span>From: {row.detail.send.mailbox}</span>}
                    {row.detail && row.detail.send.attachments.length > 0 && (
                      <span>
                        {row.detail.send.attachments.length} attachment
                        {row.detail.send.attachments.length === 1 ? '' : 's'}
                      </span>
                    )}
                    {row.status && <span className="ibx-batch-state">{row.status}</span>}
                  </span>
                </button>
                <Button variant="quiet" onClick={() => toggleExpand(row.item.item_ref, idx)}>
                  {row.isExpanded ? 'Hide' : 'Preview'}
                </Button>
                {href && (
                  <Link className="ib ibx-batch-open" href={href} aria-label={`Open ${row.subject}`} title="Open">
                    <Icon name="arrow" />
                  </Link>
                )}
              </div>
              {row.error && (
                <p className="ibx-batch-err" role="alert">
                  {row.error}
                </p>
              )}
              {row.isExpanded && row.detail && (
                <pre className="ibx-batch-body">{row.detail.body || '(empty body)'}</pre>
              )}
            </li>
          );
        })}
      </ul>
      <footer className="ibx-batch-foot">
        <Button variant="primary" busy={submitting} disabled={selectedRows.length === 0} onClick={() => void approveSelected()}>
          {selectedRows.length ? `Approve ${selectedRows.length}` : 'Approve'}
        </Button>
        <Button variant="quiet" disabled={submitting || !canSkip} onClick={() => onStep(1)}>
          Skip
        </Button>
      </footer>
    </article>
  );
}
