import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { ApiError } from '@/api/client';
import type { TaskRequirement } from '@/api/schema';
import { useActorIdentity, useIdentities } from '@/data/directory';
import { flowQuery, type ApprovalItem, type FlowItem } from '@/features/tasks/routing';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { besideThread } from '@/lib';
import { ReadFault } from '@/pagekinds';
import { askOf, heldUntil, personOf, reviewHref, sendTitle } from './model';
import {
  addressesOf,
  answerAsk,
  answerKey,
  cancelEmailSend,
  decisionShownQuery,
  emailFileUrl,
  emailSendQuery,
  taskDetailQuery,
  type TaskData,
} from './queries';
import { followSend } from './sending';
import { matterOf } from './Waiting';
import { sendToGo } from './waits';
import './ask.css';

/* A pinned, dismissible approval dock above an agent chat's message box: open approvals from that agent stay in reach
   instead of scrolling off the top. Collapsed, it never fetches an email's preview (`GET /api/v2/email/sends/{id}`
   records that the person was shown the frozen email). Clicking Review & send expands the email in place, fetches the
   frozen preview and OK hash, and lets the person send or cancel without leaving the chat. Dismissing (×) hides the
   dock for now without canceling anything, shows a quiet re-open chip, and auto-reopens when a new approval arrives. */

const DISMISS_PREFIX = 'tico-next:chat-approvals-dismissed:';
const FEEDBACK_MS = 2500;

const listeners = new Set<() => void>();
const notify = () => {
  for (const fn of listeners) fn();
};
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
};

const dismissKey = (agent: string) => `${DISMISS_PREFIX}${agent}`;

function readDismissedRaw(agent: string): string {
  if (!agent) return '';
  try {
    return sessionStorage.getItem(dismissKey(agent)) ?? '';
  } catch {
    return '';
  }
}

function writeDismissed(agent: string, ids: readonly string[]): void {
  if (!agent) return;
  try {
    if (!ids.length) sessionStorage.removeItem(dismissKey(agent));
    else sessionStorage.setItem(dismissKey(agent), JSON.stringify(ids));
  } catch {
    // Storage unavailable (private browsing or sandbox): ignore silently.
  }
  notify();
}

function useDismissed(agent: string): ReadonlySet<string> {
  const raw = useSyncExternalStore(
    subscribe,
    () => readDismissedRaw(agent),
    () => '',
  );
  return useMemo(() => {
    if (!raw) return new Set<string>();
    try {
      const parsed: unknown = JSON.parse(raw);
      return Array.isArray(parsed) ? new Set(parsed.filter((x): x is string => typeof x === 'string')) : new Set<string>();
    } catch {
      return new Set<string>();
    }
  }, [raw]);
}

const emailIn = (shows: readonly string[]) => shows.find((x) => x.startsWith('email:'))?.slice(6) || null;
const hasAsk = (sub: TaskData, requirement: string) => !!sub.to_leave?.some((r) => r.requirement_id === requirement);

interface ApprovalEntry {
  key: string;
  item: ApprovalItem;
  sub: TaskData;
  req: TaskRequirement;
  send: string | null;
}

function collapsedCopy(entry: ApprovalEntry): { title: string; sub: string } {
  const { item, sub: task, send } = entry;
  if (send) {
    const parsed = sendTitle(task.title);
    const to = parsed?.to ? personOf(parsed.to) : '';
    const matter = matterOf(task);
    const title = to ? `Send email to ${to}` : item.about?.trim() || 'Send email';
    const subject =
      parsed?.subject ||
      (matter && matter.title !== task.title ? matter.title : '') ||
      (item.about && item.about.trim() !== title ? item.about.trim() : '');
    return { title, sub: subject };
  }
  // the thing itself, as the card in the chat names it; its ask line only when it says more than the title
  const raw = item.about?.trim() || task.title || item.title;
  const bare = (s: string) => s.replace(/^approve:\s*/i, '').trim();
  const title = bare(raw) || raw;
  const line = item.ask?.line?.trim() || '';
  // dropped only when it is the title again, never when it merely mentions it
  const sub = line && bare(line).toLowerCase() !== title.toLowerCase() ? line : '';
  return { title, sub };
}

export interface ChatApprovalsProps {
  /** The agent whose waiting approvals to pin (`bot:<id>` or `bot:<slug>`). */
  agent: string;
  /** This chat's `?chat=` address so non-email Review links open beside it. */
  chat?: string;
  /** False when the viewer cannot act in this thread. */
  canPost?: boolean;
}

/** Whose approvals `agent`'s dock may pin: its OKs and page asks. */
function useAskedBy(agent: string): (it: FlowItem) => boolean {
  const actorId = useActorIdentity(agent)?.id ?? agent;
  const byId = useIdentities()?.byId;
  return (it) => {
    if (!actorId.startsWith('bot:') || (it.ask?.kind !== 'ok' && it.ask?.kind !== 'page')) return false;
    const by = it.ask.by ?? (it.ask.kind === 'page' ? it.owner_id : null);
    return !!by?.startsWith('bot:') && (byId?.[by]?.id ?? by) === actorId;
  };
}

/** What `agent`'s dock draws: each of its waiting approvals whose task is read with the ask on it (an email's only
    while its send is still to go). `on` false reads nothing and draws nothing. */
function useDockEntries(agent: string, on: boolean): ApprovalEntry[] {
  const { data } = useQuery({ ...flowQuery, enabled: on });
  const asked = useAskedBy(agent);
  const asks = on ? (data?.approvals ?? []).filter(asked) : [];
  const subs = useQueries({ queries: asks.map((it) => ({ ...taskDetailQuery(it.id), retry: false })) });

  // Refresh a cached task read once if a newly arrived approval isn't in its `to_leave` yet.
  const client = useQueryClient();
  const stale = asks
    .filter((it, i) => {
      const sub = subs[i]?.data;
      return !!sub && !hasAsk(sub, it.ask.requirement);
    })
    .map((it) => `${it.id}:${it.ask.requirement}`)
    .join(',');
  useEffect(() => {
    for (const id of new Set(stale.split(',').filter(Boolean).map((k) => k.split(':')[0]!))) {
      void client.invalidateQueries({ queryKey: taskDetailQuery(id).queryKey, exact: true });
    }
  }, [stale, client]);

  return asks.flatMap((it, i) => {
    const sub = subs[i]?.data;
    const req = sub ? askOf(sub, it.ask.requirement) : null;
    if (!sub || !req) return [];
    const send = emailIn(it.ask?.shows ?? []);
    if (send && !sendToGo(sub, send)) return [];
    return [{ key: `${it.id}:${it.ask.requirement}`, item: it, sub, req, send }];
  });
}

/** Which approvals `agent`'s dock holds now (dismissed to its chip included, a thread being archived too): a chat that
    draws the dock draws each of them there alone. One the dock cannot draw (its task unread, refused) is not held, so
    the chat keeps its own card for it (Tico's card under a message that links it, OkCard). */
export function usePinnedBy(agent: string): (it: FlowItem) => boolean {
  const on = !!(useActorIdentity(agent)?.id ?? agent).startsWith('bot:');
  const held = new Set(useDockEntries(agent, on).map((e) => e.key));
  return (it) => !!it.ask && held.has(`${it.id}:${it.ask.requirement}`);
}

export function ChatApprovals({ agent, chat, canPost = true }: ChatApprovalsProps) {
  const actorId = useActorIdentity(agent)?.id ?? agent;
  const on = !!actorId?.startsWith('bot:') && canPost;
  const entries = useDockEntries(agent, on);

  const dismissed = useDismissed(actorId);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ text: string; at: number } | null>(null);
  // Lifted above InlineEmailPreview so optimistic removal + rollback on a failed OK/cancel never drops the refusal.
  const [actionError, setActionError] = useState<{ key: string; text: string } | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (!feedback) return;
    const timer = setTimeout(() => setFeedback(null), FEEDBACK_MS);
    return () => clearTimeout(timer);
  }, [feedback]);

  if (!on) return null;

  if (!entries.length) {
    if (!feedback) return null;
    return (
      <div className="chat-ok-done" role="status">
        <Icon name="check" />
        <span>{feedback.text}</span>
      </div>
    );
  }

  const undismissed = entries.filter((e) => !dismissed.has(e.key));
  const isDismissed = undismissed.length === 0;

  if (isDismissed) {
    return (
      <div className="chat-ok-bar">
        <button
          type="button"
          className="chat-ok-pill"
          aria-label={`Show ${entries.length} waiting ${entries.length === 1 ? 'approval' : 'approvals'}`}
          onClick={() => writeDismissed(actorId, [])}
        >
          <FlowMark size={8} />
          <span>{entries.length} to OK</span>
        </button>
      </div>
    );
  }

  // Prefer the user's explicit cycle pick when still present (unless it was dismissed and a new one auto-reopened the dock).
  const picked = selectedKey ? entries.find((e) => e.key === selectedKey) : undefined;
  const active = (picked && !dismissed.has(picked.key) ? picked : undefined) ?? undismissed[0] ?? entries[0]!;
  const expanded = !!active.send && expandedKey === active.key;
  const more = entries.length - 1;
  const copy = collapsedCopy(active);

  const cycle = () => {
    const idx = entries.findIndex((e) => e.key === active.key);
    const next = entries[(idx + 1) % entries.length];
    if (!next) return;
    setExpandedKey(null);
    setActionError(null);
    setSelectedKey(next.key);
    // Cycling explicitly brings every item in the stack into view if any older one was previously dismissed.
    if (dismissed.size > 0) writeDismissed(actorId, []);
  };

  const dismiss = () => {
    setExpandedKey(null);
    setActionError(null);
    writeDismissed(actorId, [...new Set([...dismissed, ...entries.map((e) => e.key)])]);
  };

  const activeError = actionError?.key === active.key ? actionError.text : '';

  const reportError = (key: string, text: string) => {
    if (mounted.current) setActionError({ key, text });
    else toast({ text, kind: 'failed' });
  };

  const clearError = (key: string) => {
    if (mounted.current) setActionError((cur) => (cur?.key === key ? null : cur));
  };

  if (expanded && active.send) {
    return (
      <InlineEmailPreview
        key={active.key}
        entry={active}
        send={active.send}
        title={copy.title}
        more={more}
        error={activeError}
        onError={(text) => reportError(active.key, text)}
        onClearError={() => clearError(active.key)}
        onCycle={more > 0 ? cycle : undefined}
        onCollapse={() => {
          setExpandedKey(null);
          clearError(active.key);
        }}
        onDismiss={dismiss}
        onApproved={() => {
          setExpandedKey(null);
          clearError(active.key);
          setFeedback({ text: 'Queued to send', at: Date.now() });
        }}
        onCanceled={() => {
          setExpandedKey(null);
          clearError(active.key);
          setFeedback({ text: 'Send canceled', at: Date.now() });
        }}
      />
    );
  }

  return (
    <section className="answer askcard chat-ok" aria-label="Waiting approval" data-target={`chat-approval:${active.key}`}>
      <div className="chat-ok-row">
        <FlowMark />
        {/* one line: the thing, what else its ask says, when it was asked */}
        <div className="chat-ok-info">
          <b className="chat-ok-title">{copy.title}</b>
          {copy.sub && <span className="chat-ok-sub">{copy.sub}</span>}
          {active.item.since && <Ago at={active.item.since} className="chat-ok-age" />}
        </div>
        <div className="chat-ok-acts">
          {more > 0 && (
            <button
              type="button"
              className="chat-ok-more"
              onClick={cycle}
              aria-label={`Next waiting approval, ${more} more`}
            >
              +{more} more
            </button>
          )}
          {active.send ? (
            <button type="button" className="btn btn-fill chat-ok-go" onClick={() => setExpandedKey(active.key)}>
              Review &amp; send
            </button>
          ) : (
            <Link className="btn btn-fill chat-ok-go" href={besideThread(reviewHref(active.sub, active.req), chat)}>
              <span>Review</span>
              <Icon name="chevron" />
            </Link>
          )}
          <IconButton icon="close" size="sm" quiet label="Hide waiting approvals" onClick={dismiss} />
        </div>
      </div>
      {activeError && (
        <p className="an-err" role="alert">
          {activeError}
        </p>
      )}
    </section>
  );
}

/** Mounted ONLY after the user clicks Review & send: fetches GET /api/v2/email/sends/{id} (recording the server-side
    preview receipt) and GET /api/v2/oks/{rid} so the OK grant binds to the exact frozen email content shown. */
function InlineEmailPreview({
  entry,
  send,
  title,
  more,
  error,
  onError,
  onClearError,
  onCycle,
  onCollapse,
  onDismiss,
  onApproved,
  onCanceled,
}: {
  entry: ApprovalEntry;
  send: string;
  title: string;
  more: number;
  error: string;
  onError: (text: string) => void;
  onClearError: () => void;
  onCycle?: () => void;
  onCollapse: () => void;
  onDismiss: () => void;
  onApproved: () => void;
  onCanceled: () => void;
}) {
  const { sub, req } = entry;
  const mail = useQuery(emailSendQuery(sub.id, send));
  const shown = useQuery(decisionShownQuery(sub.id, req.requirement_id, sub.version, send, false));
  const [sending, setSending] = useState(false);
  const [canceling, setCanceling] = useState(false);

  const busy = sending || canceling;
  const preview = shown.data;
  const incomplete = mail.data?.preview_complete === false || (preview?.complete === false && !shown.isPlaceholderData);
  const ready =
    !busy &&
    !mail.isPending &&
    !mail.isError &&
    !shown.isPending &&
    !shown.isError &&
    !!mail.data &&
    mail.data.preview_complete !== false &&
    preview?.complete === true &&
    !shown.isPlaceholderData;
  const who = mail.data ? addressesOf(mail.data) : null;
  const parsed = sendTitle(sub.title);
  const recipients = who?.to.length ? who.to : parsed?.to ? [parsed.to] : [];
  const when = heldUntil(mail.data?.not_before);
  const canOk = req.may.includes('ok');

  const onApprove = async () => {
    if (!ready || !canOk) return;
    onClearError();
    setSending(true);
    try {
      const drawn = answerKey(req, sub.visit_id);
      const out = await answerAsk(sub.id, req.requirement_id, 'ok', undefined, preview?.hash ?? null, drawn);
      const answer = out.answer_id ?? out.task?.to_leave?.find((x) => x.requirement_id === req.requirement_id)?.answer?.id;
      followSend({ send, to: recipients, task: sub.id, answer });
      onApproved();
    } catch (e) {
      if (e instanceof ApiError && e.code?.startsWith('task_changed')) {
        void shown.refetch();
        void mail.refetch();
      }
      onError((e instanceof ApiError && e.message) || 'Not sent. Try again.');
    } finally {
      setSending(false);
    }
  };

  const onCancel = async () => {
    if (busy) return;
    onClearError();
    setCanceling(true);
    try {
      await cancelEmailSend(sub.id, req.requirement_id, send);
      toast({ text: 'Canceled', name: mail.data?.send.subject || title });
      onCanceled();
    } catch (e) {
      onError((e instanceof ApiError && e.message) || 'Couldn’t cancel. Try again.');
    } finally {
      setCanceling(false);
    }
  };

  return (
    <section className="answer askcard chat-ok is-open" aria-label="Email approval preview" data-target={`chat-approval:${entry.key}`}>
      <div className="chat-ok-head">
        <FlowMark />
        <b className="chat-ok-title">{title}</b>
        {when && <span className="askcard-note">{when}</span>}
        <span className="grow" />
        {more > 0 && onCycle && (
          <button
            type="button"
            className="chat-ok-more"
            onClick={onCycle}
            aria-label={`Next waiting approval, ${more} more`}
          >
            +{more} more
          </button>
        )}
        <IconButton icon="close" size="sm" quiet label="Hide waiting approvals" onClick={onDismiss} />
      </div>

      {mail.isPending ? (
        <p className="chat-ok-state" role="status">
          Loading email…
        </p>
      ) : mail.isError ? (
        <p className="an-err" role="alert">
          <ReadFault what="The email" reads={[mail]} inline />
        </p>
      ) : mail.data ? (
        <>
          <dl className="chat-ok-env">
            {mail.data.send.mailbox && (
              <>
                <dt>From</dt>
                <dd>{mail.data.send.mailbox}</dd>
              </>
            )}
            <dt>To</dt>
            <dd>{who?.to.join(', ') ?? ''}</dd>
            {who && who.cc.length > 0 && (
              <>
                <dt>Cc</dt>
                <dd>{who.cc.join(', ')}</dd>
              </>
            )}
            {who && who.bcc.length > 0 && (
              <>
                <dt>Bcc</dt>
                <dd>{who.bcc.join(', ')}</dd>
              </>
            )}
            <dt>Subject</dt>
            <dd className="chat-ok-subj">{mail.data.send.subject}</dd>
          </dl>
          {mail.data.files.length > 0 && (
            <div className="askcard-files">
              {mail.data.files.map((f) => (
                <a key={f.part} className="file" href={emailFileUrl(send, f.part)} download={f.name}>
                  <Icon name="file" />
                  <span>{f.name}</span>
                  {f.archived && <em>Archived</em>}
                </a>
              ))}
            </div>
          )}
          <div className="chat-ok-body" role="region" aria-label="Email body">
            {mail.data.body}
          </div>
        </>
      ) : null}

      {(error || shown.isError || incomplete) && (
        <p className="an-err" role="alert">
          {error ||
            (shown.isError ? (
              <ReadFault what="Approval details" reads={[shown]} inline />
            ) : (
              <>
                Part of the email did not load
                <Button
                  variant="quiet"
                  onClick={() => {
                    void mail.refetch();
                    void shown.refetch();
                  }}
                >
                  Try again
                </Button>
              </>
            ))}
        </p>
      )}

      <div className="an-row chat-ok-foot">
        <Button variant="quiet" disabled={busy} onClick={onCollapse}>
          Collapse
        </Button>
        <span className="grow" />
        <Button disabled={busy} busy={canceling} onClick={onCancel}>
          Cancel send
        </Button>
        {canOk && (
          <button
            type="button"
            className="btn btn-fill chat-ok-send"
            disabled={!ready}
            aria-busy={sending || undefined}
            onClick={() => void onApprove()}
          >
            <span>OK</span>
            <span className="chat-ok-sep" aria-hidden="true">
              ·
            </span>
            <span>Send email</span>
          </button>
        )}
      </div>
    </section>
  );
}
