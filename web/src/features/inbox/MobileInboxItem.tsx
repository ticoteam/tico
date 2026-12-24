import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { refusalFor, run, useAction } from '@/actions';
import type { NeedsYouItem } from '@/api/schema';
import { clock } from '@/conversation';
import { directoryQuery, meQuery, queryClient, useMyId } from '@/data';
import { useActorIdentity } from '@/data/directory';
import {
  accessDone,
  ActionShown,
  answerKey,
  askOf,
  changesAskedOf,
  companyPauseQuery,
  decisionName,
  decisionShownQuery,
  declineAccess,
  effectOf,
  emailOf,
  emailSendQuery,
  failedToast,
  fixHref,
  followSend,
  grantAccess,
  grantKeyDrop,
  heldUntil,
  holdName,
  holdQuery,
  keyDropDone,
  moveTask as moveTaskApi,
  othersHeld,
  requestFrom,
  resumeCompany,
  reviewHref,
  reviewOf,
  RuleShown,
  saveKey,
  sendStateQuery,
  targetOf,
  taskDetailQuery,
  type AnswerKey,
  type Hold,
  type TaskData,
} from '@/features/task/exports';
import { flowCountQuery, flowQuery, pausedOf } from '@/features/tasks/routing';
import { pauseQuery, whoHref } from '@/features/team/routing';
import { senderName } from '@/features/threads/routing';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { idWords, isTico, TICO_NAME } from '@/lib/actors';
import { ReadFault } from '@/pagekinds';
import { Dot } from '@/tico/dot';
import { isDocumentApproval, lineOf, MailBody, SideChatBody, SideSegment, TaskRequest, ThreadBody } from './InboxCard';
import {
  emailApprovalSummary,
  isRewriteEligible,
  keyRequestTitle,
  splitAskLead,
  useRevealableRewrite,
  useScopedFeedbackDraft,
  useStableRewrite,
} from './mobileRewrite';
import { rereadInbox, type InboxItem, type InboxItemRewrite } from './queries';
import { answeredHere, answerLabel, inlineOf, nativeHref, pendingKey, returnToOwner, type Triage } from './triage';

const mateHref = (id: string | null | undefined) => {
  const m = id ? /^(agent|bot|person|human):(.+)$/.exec(id) : null;
  return m ? `/team/${encodeURIComponent(m[2]!)}` : null;
};

/** Resolve requester display identity for the mobile header row (Avatar + name left, date right). */
function useRequester(item: InboxItem, overrideActor?: string | null) {
  const me = useMyId();
  const actorId = item.lane === 'mail' ? null : (overrideActor ?? item.sender ?? null);
  const system = item.lane !== 'mail' && isTico(actorId);
  const actor = useActorIdentity(item.lane === 'mail' || system ? null : actorId);
  const self =
    item.lane !== 'mail' &&
    !system &&
    !!me &&
    !!actorId &&
    (actorId === me || actor?.id === me || actorId.replace(/^person:/, 'human:') === me);
  const name =
    item.lane === 'mail'
      ? senderName({ from_header: item.sender }) || item.sender || 'Sender'
      : system
        ? TICO_NAME
        : actor?.name ?? (actorId ? idWords(actorId) : '');
  const href = item.lane === 'mail' || system ? null : mateHref(actorId);
  return { name, self, system, actor, href };
}

/** Clean mobile card header: avatar + requester name left, date right. No lane chips, workspace labels, or tags. */
function MobileCardHead({ item, overrideActor }: { item: InboxItem; overrideActor?: string | null }) {
  const { name, self, system, actor, href } = useRequester(item, overrideActor);
  const display = self ? 'You' : name;
  const face = display ? (
    <>
      <Avatar
        kind={system ? 'agent' : actor?.kind ?? 'person'}
        name={name || display}
        hue={actor?.hue}
        dot={system ? <Dot size={28} still /> : undefined}
        size={28}
        decorative
      />
      <span className="ibx-mob-name">{display}</span>
    </>
  ) : null;
  return (
    <header className="ibx-mob-head">
      <div className="ibx-mob-who">
        {face &&
          (href && !self ? (
            <Link className="ibx-mob-from is-link" href={href} title={`Open ${display}`}>
              {face}
            </Link>
          ) : (
            <span className="ibx-mob-from">{face}</span>
          ))}
      </div>
      {item.created_at && <Ago at={item.created_at} />}
    </header>
  );
}

/** Portal a pinned bottom dock into the page's fixed mobile slot (or render inline when mounted standalone in tests). */
function DockPortal({ dock, itemRef, children }: { dock?: HTMLElement | null; itemRef: string; children: ReactNode }) {
  const footer = (
    <footer className="ibx-mob-dock" data-testid={`inbox-acts:${itemRef}`}>
      {children}
    </footer>
  );
  if (dock === undefined) return footer;
  if (!dock) return null;
  return createPortal(footer, dock);
}

const Loading = () => (
  <div className="ibx-ask-bone" role="status" aria-label="Loading what it asks">
    <span className="ibx-bone-line" />
    <span className="ibx-bone-line is-short" />
  </div>
);

/** Compact accessible disclosure for email To/Cc/Bcc rows: singletons stay inline; multiple addresses fold behind
    a button (`Bcc 24 recipients`) that expands the full list on demand. */
function EmailRecipientRow({ label, addresses }: { label: 'To' | 'Cc' | 'Bcc'; addresses: readonly string[] }) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  if (addresses.length === 0) return null;
  if (addresses.length === 1) {
    return (
      <div className="ibx-mob-env-row">
        <span className="ibx-mob-env-k">{label}</span>
        <span className="ibx-mob-env-v">{addresses[0]}</span>
      </div>
    );
  }
  return (
    <div className="ibx-mob-env-row is-multi">
      <button
        type="button"
        className="ibx-mob-env-toggle"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen((v) => !v)}
      >
        <span className="ibx-mob-env-summary">{`${label} ${addresses.length} recipients`}</span>
        <Icon name="chevron" className={open ? 'ibx-mob-env-chev is-open' : 'ibx-mob-env-chev'} />
      </button>
      {open && (
        <ul id={listId} className="ibx-mob-env-list" aria-label={`${label} recipients`}>
          {addresses.map((addr, i) => (
            <li key={`${addr}:${i}`}>{addr}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Pinned bottom feedback + primary action dock for approvals.
    No autofocus; typing or active IME composition immediately removes Approve/Send and switches to Request changes +
    Discard so approval can never fire with typed feedback. Drafts are strictly scoped by identity, item, version, and
    displayed rewrite; composing stays gated until identity is known so drafts can never cross accounts. */
function MobileApprovalDock({
  item,
  dock,
  draftRewrite,
  requesterName,
  canRequestChanges,
  canApprove,
  primaryLabel,
  reviewLink,
  approveDisabled,
  approveBusy,
  requestBusy,
  requestDisabled,
  needsReview = false,
  onAcknowledgeReview,
  onApprove,
  onRequestChanges,
}: {
  item: InboxItem;
  dock?: HTMLElement | null;
  draftRewrite?: InboxItemRewrite | null;
  requesterName: string;
  canRequestChanges: boolean;
  canApprove: boolean;
  primaryLabel: string;
  reviewLink?: string;
  approveDisabled: boolean;
  approveBusy: boolean;
  requestBusy: boolean;
  requestDisabled: boolean;
  needsReview?: boolean;
  onAcknowledgeReview?: () => void;
  onApprove: () => void;
  onRequestChanges: (note: string) => Promise<boolean>;
}) {
  const me = useQuery(meQuery).data?.id;
  const canCompose = canRequestChanges && !!me;
  const { text: feedback, setText: setFeedback, discard, key: draftKey } = useScopedFeedbackDraft(item, me, draftRewrite);
  const [comp, setComp] = useState<{ key: string; active: boolean }>({ key: draftKey, active: false });
  const [trackedDraft, setTrackedDraft] = useState<{
    me: string | undefined;
    ref: string;
    key: string;
    text: string;
    recoverable: string | null;
  }>(() => ({
    me,
    ref: item.item_ref,
    key: draftKey,
    text: feedback,
    recoverable: null,
  }));
  let recoverable = trackedDraft.recoverable;
  if (trackedDraft.me !== me || trackedDraft.ref !== item.item_ref) {
    recoverable = null;
    setTrackedDraft({ me, ref: item.item_ref, key: draftKey, text: feedback, recoverable: null });
  } else if (trackedDraft.key !== draftKey) {
    recoverable =
      trackedDraft.text.trim().length > 0 && feedback.length === 0
        ? trackedDraft.text
        : feedback.length > 0
          ? null
          : trackedDraft.recoverable;
    setTrackedDraft({ me, ref: item.item_ref, key: draftKey, text: feedback, recoverable });
  } else if (trackedDraft.text !== feedback) {
    recoverable = feedback.length > 0 ? null : trackedDraft.recoverable;
    setTrackedDraft({ me, ref: item.item_ref, key: draftKey, text: feedback, recoverable });
  }

  const inputRef = useRef<HTMLInputElement>(null);
  const composingRef = useRef(false);
  useEffect(() => {
    composingRef.current = false;
  }, [draftKey]);

  const composing = canCompose && comp.key === draftKey && comp.active;
  const hasTrimmedFeedback = canCompose && feedback.trim().length > 0;
  const feedbackActive = canCompose && (composing || feedback.length > 0);
  const busy = approveBusy || requestBusy;
  const blockedRequest = requestDisabled || needsReview;

  const clearDraft = () => {
    composingRef.current = false;
    setComp({ key: draftKey, active: false });
    if (inputRef.current) inputRef.current.value = '';
    discard();
  };

  const submitChanges = async () => {
    const trimmed = feedback.trim();
    if (!canCompose || !trimmed || composing || composingRef.current || blockedRequest) return;
    const ok = await onRequestChanges(trimmed);
    if (ok) clearDraft();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing || composingRef.current || composing) return;
    e.preventDefault();
    if (hasTrimmedFeedback && !blockedRequest) void submitChanges();
  };

  const placeholder = requesterName ? `Feedback for ${requesterName}…` : 'Feedback…';
  const inputLabel = requesterName ? `Feedback for ${requesterName}` : 'Feedback';

  return (
    <DockPortal dock={dock} itemRef={item.item_ref}>
      {canRequestChanges && (
        <input
          ref={inputRef}
          type="text"
          className="ibx-mob-feedback"
          value={feedback}
          maxLength={4000}
          disabled={busy || !me}
          placeholder={placeholder}
          aria-label={inputLabel}
          onChange={(e) => {
            if (!me) return;
            setFeedback(e.currentTarget.value);
          }}
          onCompositionStart={() => {
            if (!me) return;
            composingRef.current = true;
            setComp({ key: draftKey, active: true });
          }}
          onCompositionEnd={(e) => {
            composingRef.current = false;
            setComp({ key: draftKey, active: false });
            if (!me) return;
            setFeedback(e.currentTarget.value);
          }}
          onKeyDown={onKeyDown}
        />
      )}
      {feedbackActive && canCompose ? (
        <div className="ibx-mob-dock-stack">
          {needsReview && reviewLink && (
            <Link className="btn btn-quiet ibx-mob-secondary" href={reviewLink}>
              {primaryLabel}
            </Link>
          )}
          {needsReview && onAcknowledgeReview && (
            <Button variant="quiet" className="ibx-mob-secondary" disabled={busy} onClick={onAcknowledgeReview}>
              Changes reviewed
            </Button>
          )}
          <Button
            variant="primary"
            className="ibx-mob-primary"
            busy={requestBusy}
            disabled={blockedRequest || composing || !hasTrimmedFeedback}
            onClick={() => void submitChanges()}
          >
            Request changes
          </Button>
          <Button variant="quiet" className="ibx-mob-secondary" disabled={requestBusy} onClick={clearDraft}>
            Discard
          </Button>
        </div>
      ) : (
        <>
          {canCompose && recoverable && (
            <Button variant="quiet" className="ibx-mob-secondary" disabled={busy} onClick={() => setFeedback(recoverable)}>
              Restore draft
            </Button>
          )}
          {reviewLink ? (
            needsReview && onAcknowledgeReview ? (
              <div className="ibx-mob-dock-stack">
                <Button variant="quiet" className="ibx-mob-secondary" disabled={busy} onClick={onAcknowledgeReview}>
                  Changes reviewed
                </Button>
                <Link className="btn btn-fill ibx-mob-primary" href={reviewLink}>
                  {primaryLabel}
                </Link>
              </div>
            ) : (
              <Link className="btn btn-fill ibx-mob-primary" href={reviewLink}>
                {primaryLabel}
              </Link>
            )
          ) : canApprove ? (
            needsReview && onAcknowledgeReview ? (
              <div className="ibx-mob-dock-stack">
                <Button variant="quiet" className="ibx-mob-secondary" disabled={busy} onClick={onAcknowledgeReview}>
                  Changes reviewed
                </Button>
                <Button variant="primary" className="ibx-mob-primary" busy={approveBusy} disabled>
                  {primaryLabel}
                </Button>
              </div>
            ) : (
              <Button
                variant="primary"
                className="ibx-mob-primary"
                busy={approveBusy}
                disabled={approveDisabled || feedbackActive || needsReview}
                onClick={() => {
                  if (
                    approveDisabled ||
                    needsReview ||
                    (canCompose && (composingRef.current || composing || feedback.length > 0 || (inputRef.current?.value.length ?? 0) > 0))
                  )
                    return;
                  onApprove();
                }}
              >
                {primaryLabel}
              </Button>
            )
          ) : needsReview && onAcknowledgeReview ? (
            <Button variant="quiet" className="ibx-mob-secondary" disabled={busy} onClick={onAcknowledgeReview}>
              Changes reviewed
            </Button>
          ) : null}
        </>
      )}
    </DockPortal>
  );
}

/** Mobile simplified ask item: email approvals (deterministic, authoritative emailSendQuery, full single scroll),
    versioned doc approvals (Review vN first), and other task approvals (plain OK, bound rule, bound outbound action). */
function MobileAskItem({
  item,
  triage,
  dock,
}: {
  item: InboxItem;
  triage: Triage;
  dock?: HTMLElement | null;
}) {
  const qc = useQueryClient();
  const me = useQuery(meQuery).data?.id;
  const taskId = item.task_id!;
  const rid = item.requirement_id!;
  const detailQuery = useQuery(taskDetailQuery(taskId));
  const detail = detailQuery.data;
  const r = detail ? askOf(detail, rid) : null;
  const send = emailOf(r);
  const docReview = !!(r && isDocumentApproval(r));
  const isOutbound = !!r?.shows?.some((s) => s.startsWith('outbound:'));
  const isRuleShow = !!r?.shows?.some((s) => s.startsWith('rule:'));
  const shown = useQuery({
    ...decisionShownQuery(taskId, rid, detail?.version ?? 0, send, isOutbound),
    enabled: !!detail && !!r && !docReview,
  });
  const mail = useQuery({
    ...emailSendQuery(taskId, send ?? ''),
    enabled: !!detail && !!send,
  });
  const sendState = useQuery({ ...sendStateQuery(send ?? ''), enabled: false }).data;

  const approve = useAction('task.approve');
  const request = useAction('task.requestChanges');
  const [error, setError] = useState('');
  const [refreshingScope, setRefreshingScope] = useState<string | null>(null);
  const [seenState, setSeenState] = useState<{ scope: string; key: string | null }>({ scope: '', key: null });
  const here = useRef(true);
  const recoveringScopeRef = useRef<string | null>(null);
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);

  const requesterActor = r?.asked_by ?? detail?.owner_id ?? item.sender ?? null;
  const { name: requesterName } = useRequester(item, requesterActor);

  const likelyEmail = !detail && (item.line === 'Send this email?' || item.title.startsWith('Send: '));
  const rewriteEligible =
    !likelyEmail &&
    !!detail &&
    isRewriteEligible(item, {
      isEmailApproval: !!send,
      isBoundStructured: !!(shown.data?.rule || shown.data?.action || isOutbound || isRuleShow),
    });
  const stableRewrite = useStableRewrite(item, rewriteEligible);

  const preview = shown.isPlaceholderData || shown.isError ? undefined : shown.data;
  const drawn = r && detail ? answerKey(r, detail.visit_id) : undefined;
  const mailData = mail.isPlaceholderData || mail.isError ? undefined : mail.data;
  const emailSummary = emailApprovalSummary(mailData);
  const mailHash = typeof mailData?.shown_hash === 'string' && mailData.shown_hash.trim() ? mailData.shown_hash : null;
  const previewHash = typeof preview?.hash === 'string' && preview.hash.trim() ? preview.hash : null;
  const emailHashMatch = !!send && mailHash !== null && previewHash !== null && mailHash === previewHash;
  const emailMismatch =
    !!send &&
    !mail.isPending &&
    !shown.isPending &&
    !mail.isError &&
    !shown.isError &&
    !mail.isPlaceholderData &&
    !shown.isPlaceholderData &&
    !!mailData &&
    mailData.preview_complete === true &&
    preview?.complete === true &&
    !emailHashMatch;
  const ready = send
    ? preview?.complete === true && !!mailData && mailData.preview_complete === true && emailSummary.hasData && emailHashMatch
    : preview?.complete === true && (r?.kind !== 'page' || !!drawn);

  // Scope seen state to the open ask (excluding item_version) so updates arriving while open never silently replace
  // reviewed content; the user must explicitly acknowledge the new visible content before approving or requesting changes.
  const seenScope = `${item.item_ref}:${rid}`;
  const scopeRef = useRef(seenScope);
  useEffect(() => {
    scopeRef.current = seenScope;
  }, [seenScope]);
  const rewriteSig = stableRewrite ? `\u0000rw:${stableRewrite.ask}\u0000${stableRewrite.context ?? ''}` : '';
  const keyFor = (
    nextDetail: typeof detail,
    nextR: typeof r,
    nextPreview: typeof preview,
    nextMail: typeof mailData,
  ): string | null => {
    if (!nextDetail || !nextR) return null;
    const nextSend = emailOf(nextR);
    const nextDocReview = isDocumentApproval(nextR);
    const nextDrawn = answerKey(nextR, nextDetail.visit_id);
    if (nextDocReview) {
      const nextTarget = targetOf(nextR);
      const nextReqVer = nextR.approval?.version ?? nextR.page?.version ?? nextR.earlier?.version ?? nextTarget?.version;
      const nextDoc = nextTarget
        ? nextDetail.documents?.find((d) => d.file_id === nextTarget.id && (nextReqVer == null || d.version === nextReqVer))
        : undefined;
      const nextVer = nextReqVer ?? nextDoc?.version;
      const pagePart = nextDrawn?.page_version ?? (nextTarget ? `${nextTarget.id}@${nextVer ?? ''}` : '');
      const visitPart = nextDrawn?.visit_id ?? nextDetail.visit_id ?? '';
      return `doc:${item.item_version}:${nextDetail.id}:${nextDetail.version ?? ''}:${pagePart}:${visitPart}${rewriteSig}`;
    }
    const nextMailHash = typeof nextMail?.shown_hash === 'string' && nextMail.shown_hash.trim() ? nextMail.shown_hash : null;
    const nextPreviewHash = typeof nextPreview?.hash === 'string' && nextPreview.hash.trim() ? nextPreview.hash : null;
    const nextReady = nextSend
      ? nextPreview?.complete === true &&
        !!nextMail &&
        nextMail.preview_complete === true &&
        emailApprovalSummary(nextMail).hasData &&
        nextMailHash !== null &&
        nextPreviewHash !== null &&
        nextMailHash === nextPreviewHash
      : nextPreview?.complete === true && (nextR.kind !== 'page' || !!nextDrawn);
    if (!nextReady) return null;
    if (nextSend) return `${nextSend}:${nextMailHash}:${nextDetail.visit_id ?? ''}`;
    const drawnPart = nextDrawn ? `${nextDrawn.page_version}:${nextDrawn.visit_id ?? nextDetail.visit_id ?? ''}` : (nextDetail.visit_id ?? '');
    if (nextPreviewHash) return `hash:${nextPreviewHash}:${drawnPart}:${nextDetail.version ?? ''}${rewriteSig}`;
    if (nextDrawn) return `page:${item.item_version}:${nextDetail.version ?? ''}:${drawnPart}${rewriteSig}`;
    return `ask:${item.item_version}:${nextDetail.version ?? ''}:${nextDetail.visit_id ?? ''}${rewriteSig}`;
  };
  const currentKey = keyFor(detail, r, preview, mailData);
  const visibleKey = send
    ? mailData && mailData.preview_complete === true && emailSummary.hasData && mailHash
      ? `${send}:${mailHash}:${detail?.visit_id ?? ''}`
      : null
    : currentKey;
  let seen = seenState.scope === seenScope ? seenState.key : null;
  if (seenState.scope !== seenScope) {
    seen = visibleKey;
    setSeenState({ scope: seenScope, key: visibleKey });
  } else if (visibleKey !== null && seen === null) {
    seen = visibleKey;
    setSeenState({ scope: seenScope, key: visibleKey });
  }
  const changed = currentKey !== null && seen !== null && currentKey !== seen;

  const notBefore = sendState && 'not_before' in sendState ? sendState.not_before : mailData?.not_before;
  const scheduleNote = send ? heldUntil(notBefore) : null;
  const queryFault =
    (!docReview && shown.isError) ||
    (send ? mail.isError || emailMismatch || (!!mailData && !mailData.preview_complete) : false) ||
    (!docReview && preview?.complete === false);
  const fault = !!error || queryFault;

  const refreshing = refreshingScope === seenScope;
  const busy = approve.pending || request.pending || refreshing;

  const acknowledgeChanged = () => {
    if (currentKey === null || busy) return;
    if (!docReview && !ready) return;
    setError('');
    setSeenState({ scope: seenScope, key: currentKey });
  };

  const refreshAfterTaskChanged = async (scope: string, beforeKey: string | null) => {
    recoveringScopeRef.current = scope;
    setRefreshingScope(scope);
    try {
      const detailRes = await detailQuery.refetch();
      const nextDetail = detailRes.data;
      const nextR = nextDetail ? askOf(nextDetail, rid) : null;
      const nextSend = emailOf(nextR);
      const nextDocReview = !!(nextR && isDocumentApproval(nextR));
      const nextIsOutbound = !!nextR?.shows?.some((s) => s.startsWith('outbound:'));
      const sameShownQuery =
        !!nextDetail &&
        !!detail &&
        nextDetail.version === detail.version &&
        nextSend === send &&
        nextIsOutbound === isOutbound;
      const sameMailQuery = !!nextSend && nextSend === send;

      const [nextShownRes, nextMailRes] = await Promise.all([
        nextDetail && nextR && !nextDocReview
          ? sameShownQuery
            ? shown.refetch().then((x) => ({ ok: !x.isError, data: x.data }))
            : qc
                .fetchQuery({
                  ...decisionShownQuery(taskId, rid, nextDetail.version, nextSend, nextIsOutbound),
                  staleTime: 0,
                })
                .then(
                  (data) => ({ ok: true, data }),
                  () => ({ ok: false, data: undefined }),
                )
          : Promise.resolve({ ok: true, data: undefined }),
        nextDetail && nextSend
          ? sameMailQuery
            ? mail.refetch().then((x) => ({ ok: !x.isError, data: x.data }))
            : qc
                .fetchQuery({ ...emailSendQuery(taskId, nextSend), staleTime: 0 })
                .then(
                  (data) => ({ ok: true, data }),
                  () => ({ ok: false, data: undefined }),
                )
          : Promise.resolve({ ok: true, data: undefined }),
      ]);

      const hasQueryFault = detailRes.isError || !nextShownRes.ok || !nextMailRes.ok;
      const nextKey = keyFor(
        nextDetail,
        nextR,
        nextShownRes.ok ? nextShownRes.data : undefined,
        nextMailRes.ok ? nextMailRes.data : undefined,
      );
      const nextReady = nextKey !== null;
      const previewChanged = nextReady && nextKey !== beforeKey;
      return { previewChanged, hasQueryFault, nextReady };
    } finally {
      if (recoveringScopeRef.current === scope) recoveringScopeRef.current = null;
      if (here.current) setRefreshingScope((prev) => (prev === scope ? null : prev));
    }
  };

  const onApprove = async () => {
    const scope = seenScope;
    if (docReview || !detail || !r || !ready || changed || busy || recoveringScopeRef.current === scope) return;
    const shownHash = send ? mailHash : previewHash;
    if (send && !shownHash) return;
    const beforeKey = currentKey;
    setError('');
    const res = await approve.run({
      task: detail.id,
      requirement: r.requirement_id,
      shown: shownHash,
      ...(drawn && { key: drawn }),
    });
    if (!res.ok) {
      if (res.error?.startsWith('task_changed') && here.current && scopeRef.current === scope) {
        const outcome = await refreshAfterTaskChanged(scope, beforeKey);
        if (!here.current || scopeRef.current !== scope) return;
        if (outcome.previewChanged) return;
        const msg = failedToast(res);
        toast(msg);
        if (!outcome.hasQueryFault && outcome.nextReady) setError(msg.name ?? msg.text);
        triage.release(item, true);
        return;
      }
      const msg = failedToast(res);
      setError(msg.name ?? msg.text);
      void answeredHere(triage, item, false);
      return;
    }
    const out = res.out as { answer_id?: string; task?: TaskData } | undefined;
    const answer = out?.answer_id ?? out?.task?.to_leave?.find((x) => x.requirement_id === r.requirement_id)?.answer?.id;
    if (send) {
      followSend({ send, to: emailSummary.allRecipients, task: detail.id, answer });
    } else {
      const name = decisionName(detail, r);
      toast({
        text: 'Approved',
        name,
        ...(answer && {
          action: {
            label: 'Undo',
            run: () =>
              void run('task.undoAnswer', { task: detail.id, answer }, { via: 'click' }).then((u) =>
                u.ok ? undefined : toast(failedToast(u)),
              ),
          },
        }),
      });
    }
    void answeredHere(triage, item, true);
  };

  const onRequestChanges = async (note: string): Promise<boolean> => {
    const scope = seenScope;
    if (!detail || !r || changed || busy || recoveringScopeRef.current === scope) return false;
    const beforeKey = currentKey;
    setError('');
    const on: AnswerKey | undefined = answerKey(r, detail.visit_id);
    const res = await request.run({
      task: detail.id,
      requirement: r.requirement_id,
      note,
      ...(on && { key: on }),
    });
    if (!res.ok) {
      if (res.error?.startsWith('task_changed') && here.current && scopeRef.current === scope) {
        const outcome = await refreshAfterTaskChanged(scope, beforeKey);
        if (!here.current || scopeRef.current !== scope) return false;
        if (outcome.previewChanged) return false;
        const msg = failedToast(res);
        toast(msg);
        if (!outcome.hasQueryFault && outcome.nextReady) setError(msg.name ?? msg.text);
        triage.release(item, true);
        return false;
      }
      const msg = failedToast(res);
      setError(msg.name ?? msg.text);
      void answeredHere(triage, item, false);
      return false;
    }
    void answeredHere(triage, item, true);
    return true;
  };

  // Loading / error states for task detail
  if (detailQuery.isError) {
    const fallback = lineOf(item) || item.title;
    return (
      <>
        <MobileCardHead item={item} />
        <h2 className="ibx-mob-title">{fallback}</h2>
        <p className="an-err" role="alert">
          <ReadFault what="This ask" reads={[detailQuery]} inline />
        </p>
      </>
    );
  }
  if (!detail) {
    return (
      <>
        <MobileCardHead item={item} />
        <Loading />
      </>
    );
  }

  // Already answered / changes asked
  if (!r) {
    const asked = changesAskedOf(detail, me);
    const at = asked ? clock(asked.answer?.at) : '';
    return (
      <>
        <MobileCardHead item={item} overrideActor={requesterActor} />
        <h2 className="ibx-mob-title">{lineOf(item) || item.title}</h2>
        {asked && <p className="ibx-mob-note">{at ? `Changes asked, ${at}` : 'Changes asked'}</p>}
      </>
    );
  }

  // 1) Email Approval: deterministic title + Send label, compact To/Cc/Bcc disclosures, uncut body & attachments
  if (send) {
    const files = mailData?.files ?? [];
    return (
      <>
        <MobileCardHead item={item} overrideActor={requesterActor} />
        <h2 className="ibx-mob-title">{emailSummary.title}</h2>
        {((!fault && scheduleNote) || (!queryFault && changed)) && (
          <div className="ibx-mob-meta">
            {!fault && scheduleNote && <span className="ibx-mob-note">{scheduleNote}</span>}
            {!queryFault && changed && (
              <span className="ibx-mob-note" role="status">
                Updated while open — review before sending
              </span>
            )}
          </div>
        )}
        {mail.isPending ? (
          <Loading />
        ) : mailData ? (
          <div className="ibx-mob-email">
            <div key={send} className="ibx-mob-env" role="group" aria-label="Email details">
              <EmailRecipientRow label="To" addresses={emailSummary.to} />
              <EmailRecipientRow label="Cc" addresses={emailSummary.cc} />
              <EmailRecipientRow label="Bcc" addresses={emailSummary.bcc} />
              <div className="ibx-mob-env-row">
                <span className="ibx-mob-env-k">Subject</span>
                <span className="ibx-mob-env-v ibx-mob-env-subj" data-target={`email:${send}#subject`}>
                  {mailData.send.subject || '(no subject)'}
                </span>
              </div>
            </div>
            <div className="ibx-mob-email-body" role="region" aria-label="Email body">
              {mailData.body}
            </div>
            {files.length > 0 && (
              <div className="askcard-files ibx-mob-files" aria-label="Attachments">
                {files.map((f) => (
                  <span key={f.part} className="file">
                    <Icon name="file" />
                    <span>{f.name}</span>
                    {f.archived && <em>Archived</em>}
                  </span>
                ))}
              </div>
            )}
          </div>
        ) : null}
        {fault && (
          <p className="an-err" role="alert">
            {error ||
              (mail.isError ? (
                <ReadFault what="Email" reads={[mail]} inline />
              ) : shown.isError ? (
                <ReadFault what="Part of it" reads={[shown]} inline />
              ) : (
                <>
                  {emailMismatch ? 'Email preview is out of date' : 'Part of it did not load'}
                  <Button
                    variant="quiet"
                    onClick={() => {
                      setError('');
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
        <MobileApprovalDock
          item={item}
          dock={dock}
          requesterName={requesterName}
          canRequestChanges={r.may.includes('no')}
          canApprove={r.may.includes('ok')}
          primaryLabel={emailSummary.buttonLabel}
          approveDisabled={busy || !ready || changed}
          approveBusy={approve.pending || refreshing}
          requestBusy={request.pending}
          requestDisabled={busy || !detail || changed}
          needsReview={!queryFault && changed}
          onAcknowledgeReview={acknowledgeChanged}
          onApprove={() => void onApprove()}
          onRequestChanges={onRequestChanges}
        />
      </>
    );
  }

  // 2) Document & Other Task Approvals: lead with only the question through '?' in bold, remaining requester context
  //    in plain text; omit unrelated task body when the actual question is known (full original stays in Details).
  const target = targetOf(r);
  const reqVersion = docReview ? (r.approval?.version ?? r.page?.version ?? r.earlier?.version ?? target?.version) : undefined;
  const doc =
    docReview && target
      ? detail.documents?.find((d) => d.file_id === target.id && (reqVersion == null || d.version === reqVersion))
      : undefined;
  const version = reqVersion ?? doc?.version;
  const docName = docReview ? r.approval?.document || (doc ? doc.title || doc.name : undefined) : undefined;
  const explicitAsk = (r.line || lineOf(item) || '').trim();
  const hasBoundPreview = !docReview && !!(preview?.rule || preview?.action);
  const explicitLower = explicitAsk.toLowerCase();
  const isDocLabel =
    docReview &&
    !!explicitAsk &&
    [r.approval?.document, doc?.title, doc?.name].some((s) => !!s && s.trim().toLowerCase() === explicitLower);
  const isShortDocLabel =
    docReview &&
    !!explicitAsk &&
    !/[?!\n]/.test(explicitAsk) &&
    !/\.(?:\s|$)/.test(explicitAsk) &&
    (isDocLabel || (!/^review\b/i.test(explicitAsk) && explicitAsk.length <= 40 && explicitAsk.split(/\s+/).length <= 3));

  let title: string;
  let context: string | undefined;
  if (stableRewrite) {
    const split = splitAskLead(stableRewrite.ask);
    title = split.lead || stableRewrite.ask;
    context = hasBoundPreview ? undefined : [split.rest, stableRewrite.context].filter(Boolean).join('\n\n') || undefined;
  } else if (isShortDocLabel) {
    title = `Review “${explicitAsk}”?`;
    const docTitle = doc?.title?.trim();
    const docTitleUseful =
      !!docTitle &&
      !explicitLower.includes(docTitle.toLowerCase()) &&
      (docTitle.length > explicitAsk.length || docTitle.split(/\s+/).length >= 2);
    const ctx = docTitleUseful ? docTitle : item.title.trim();
    context = ctx && !title.toLowerCase().includes(ctx.toLowerCase()) ? ctx : undefined;
  } else if (explicitAsk) {
    const split = splitAskLead(explicitAsk);
    title = split.lead;
    context = hasBoundPreview ? undefined : split.rest;
  } else {
    title = (decisionName(detail, r) || item.title).trim();
    const rawBody = (detail.request?.text || detail.body || '').trim();
    context = docReview || hasBoundPreview ? undefined : rawBody && rawBody !== title ? rawBody : undefined;
  }

  const docSpec =
    docName && !title.toLowerCase().includes(docName.toLowerCase()) && !context?.toLowerCase().includes(docName.toLowerCase())
      ? version
        ? `${docName} v${version}`
        : docName
      : undefined;
  const effect = effectOf(detail, r);
  const review = reviewOf(detail);

  return (
    <>
      <MobileCardHead item={item} overrideActor={requesterActor} />
      <h2 className="ibx-mob-title">{title}</h2>
      {(docSpec || (!fault && effect) || (!queryFault && changed) || review) && (
        <div className="ibx-mob-meta">
          {docSpec && <span className="ibx-mob-note">{docSpec}</span>}
          {!fault && effect && <span className="ibx-mob-note">{effect}</span>}
          {!queryFault && changed && (
            <span className="ibx-mob-note" role="status">
              {docReview
                ? 'Updated while open — review before requesting changes'
                : 'Updated while open — review before approving'}
            </span>
          )}
          {review && <Pill>{review}</Pill>}
        </div>
      )}
      {context && <p className="ibx-mob-ctx">{context}</p>}
      {!docReview && preview?.rule && <RuleShown rule={preview.rule} />}
      {!docReview && preview?.action && <ActionShown action={preview.action} />}
      {!docReview && target && (
        <Link className="btn btn-quiet ibx-review-ref" href={reviewHref(detail, r)}>
          View document ↗
        </Link>
      )}
      {fault && (
        <p className="an-err" role="alert">
          {error ||
            (!docReview && shown.isError ? (
              <ReadFault what="Part of it" reads={[shown]} inline />
            ) : (
              <>
                Part of it did not load
                <Button variant="quiet" onClick={() => void shown.refetch()}>
                  Try again
                </Button>
              </>
            ))}
        </p>
      )}
      <MobileApprovalDock
        item={item}
        dock={dock}
        draftRewrite={stableRewrite}
        requesterName={requesterName}
        canRequestChanges={r.may.includes('no')}
        canApprove={!docReview && r.may.includes('ok')}
        primaryLabel={docReview ? (version ? `Review v${version}` : 'Review document') : 'Approve'}
        reviewLink={docReview ? reviewHref(detail, r) : undefined}
        approveDisabled={busy || !ready || changed}
        approveBusy={!docReview && (approve.pending || refreshing)}
        requestBusy={request.pending}
        requestDisabled={busy || !detail || changed}
        needsReview={!queryFault && changed}
        onAcknowledgeReview={acknowledgeChanged}
        onApprove={() => void onApprove()}
        onRequestChanges={onRequestChanges}
      />
    </>
  );
}

/** Held write approval on mobile: full uncut held text, rule, Keep blocked + Send anyway (with nonce/whole safety). */
function MobileHoldItem({ item, triage, dock }: { item: InboxItem; triage: Triage; dock?: HTMLElement | null }) {
  const navigate = useNavigate();
  const opened = useQuery(holdQuery(item.hold_id!));
  const keep = useAction('task.keepHold');
  const send = useAction('task.sendHold');
  const [error, setError] = useState('');

  if (opened.isError) {
    const href = nativeHref(item);
    return (
      <>
        <MobileCardHead item={item} />
        <h2 className="ibx-mob-title">{lineOf(item) || item.title}</h2>
        <DockPortal dock={dock} itemRef={item.item_ref}>
          <Button variant="primary" className="ibx-mob-primary" disabled={!href} onClick={() => href && void navigate({ href })}>
            {answerLabel(item)}
          </Button>
        </DockPortal>
      </>
    );
  }
  if (!opened.data) {
    return (
      <>
        <MobileCardHead item={item} />
        <Loading />
      </>
    );
  }
  const h: Hold = opened.data;
  const ASKS = new Set(['question', 'chat_question', 'task_ask']);
  const text = ASKS.has(h.operation) ? (h.text ?? '').replace(/^(?:Ask|Shows): /gm, '') : (h.text ?? '');
  const part = h.rules.map((r) => r.part ?? '').find((p) => !!p && text.includes(p)) ?? '';
  const rule = h.rules.find((r) => r.if_broken !== 'warn') ?? h.rules[0];
  const whole = !!text && !h.text_cut;
  const sendable = whole && h.can_send && !!h.nonce;
  const busy = keep.pending || send.pending;

  const decide = async (how: 'keep' | 'send') => {
    setError('');
    const task = h.task_id;
    const on = task ? { task, hold: h.id } : { hold: h.id };
    const res = how === 'send' ? await send.run({ ...on, nonce: h.nonce }) : await keep.run(on);
    if (!res.ok) {
      const msg = failedToast(res);
      setError(msg.name ?? msg.text);
      void answeredHere(triage, item, false);
      return;
    }
    toast({ text: how === 'send' ? 'Sent anyway' : 'Kept blocked', name: holdName(h) });
    void othersHeld(task, h.id);
    void answeredHere(triage, item, true);
  };

  return (
    <>
      <MobileCardHead item={item} overrideActor={h.author} />
      <h2 className="ibx-mob-title">{holdName(h)}</h2>
      <div className="ibx-mob-hold">
        {text && (
          <blockquote className="ibx-mob-hold-text" aria-label="What was held">
            {part ? (
              <>
                {text.slice(0, text.indexOf(part))}
                <mark>{part}</mark>
                {text.slice(text.indexOf(part) + part.length)}
              </>
            ) : (
              text
            )}
            {h.text_cut ? '…' : null}
          </blockquote>
        )}
        {!!h.text_cut && <p className="hold-note">Too long to show in full</p>}
        {h.why && <p className="hold-why">{h.why}</p>}
        {rule && (
          <p className="hold-rule">
            <span>{rule.text}</span>
            {rule.description && <span className="hold-reason">{rule.description}</span>}
          </p>
        )}
      </div>
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
      <DockPortal dock={dock} itemRef={item.item_ref}>
        <div className="ibx-mob-dock-stack">
          {sendable && (
            <Button variant="primary" className="ibx-mob-primary" busy={send.pending} disabled={busy} onClick={() => void decide('send')}>
              Send anyway
            </Button>
          )}
          <Button className="ibx-mob-secondary" busy={keep.pending} disabled={busy} onClick={() => void decide('keep')}>
            Keep blocked
          </Button>
        </div>
      </DockPortal>
    </>
  );
}

const LEVEL = { read: 'Read', read_write: 'Read and write' } as const;
const ACCESS_LEVEL_PHRASE = { read: 'read only', read_write: 'read and write' } as const;
const ACCESS_ACTION = { read: 'Grant read only', read_write: 'Grant read and write' } as const;
const NOT_YET = 'The grant didn’t take effect yet';
const said = (err: unknown) => (err instanceof Error && err.message) || 'Not saved';
const keysName = (rows: readonly { key: string; tool_name: string }[]) =>
  rows.length === 1 ? `${rows[0]?.key} for ${rows[0]?.tool_name}` : `${rows.length} keys`;
const COMPANY_PAUSED = 'The company is paused';
const readNeedsYouAgain = () => Promise.all([flowQuery, flowCountQuery].map(({ queryKey }) => queryClient.invalidateQueries({ queryKey, exact: true })));

function MobileAccessRequest({
  item,
  req,
  a,
  triage,
  dock,
}: {
  item: InboxItem;
  req: NeedsYouItem;
  a: NonNullable<NeedsYouItem['access']>;
  triage: Triage;
  dock?: HTMLElement | null;
}) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const act = async (pressed: 'grant' | 'decline', level?: 'read') => {
    if (busy) return;
    setError('');
    setBusy(true);
    try {
      const out = await (pressed === 'decline' ? declineAccess(req.id, a.id) : grantAccess(req.id, a.id, level));
      if (out.state === 'open') throw new Error(NOT_YET);
      toast({ text: accessDone(pressed, out), name: a.resource_name });
      void answeredHere(triage, item, true);
    } catch (err) {
      setError(said(err));
      void answeredHere(triage, item, false);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <MobileCardHead item={item} overrideActor={a.subject} />
      <h2 className="ibx-mob-title">
        Give {a.subject_name} {ACCESS_LEVEL_PHRASE[a.level]} access to {a.resource_name}?
      </h2>
      {a.why && <p className="ibx-mob-ctx">{a.why}</p>}
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
      <DockPortal dock={dock} itemRef={item.item_ref}>
        <div className="ibx-mob-dock-stack">
          <Button variant="primary" className="ibx-mob-primary" disabled={busy} onClick={() => void act('grant')}>
            {ACCESS_ACTION[a.level]}
          </Button>
          <div className="ibx-mob-dock-row">
            {a.level === 'read_write' && (
              <Button className="ibx-mob-secondary" disabled={busy} onClick={() => void act('grant', 'read')}>
                {ACCESS_ACTION.read}
              </Button>
            )}
            <Button className="ibx-mob-secondary" disabled={busy} onClick={() => void act('decline')}>
              Decline
            </Button>
          </div>
        </div>
      </DockPortal>
    </>
  );
}

/** Direct inline masked credential field: uncontrolled ref only, never stored in React state or chat drafts,
    cleared on save and unmount; Save stays disabled until typed. */
function MobileKeyRequest({
  item,
  req,
  k,
  triage,
  dock,
}: {
  item: InboxItem;
  req: NeedsYouItem;
  k: NonNullable<NeedsYouItem['key']>;
  triage: Triage;
  dock?: HTMLElement | null;
}) {
  const [error, setError] = useState('');
  const [typed, setTyped] = useState(false);
  const [busy, setBusy] = useState(false);
  const fieldRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const el = fieldRef.current;
    return () => {
      if (el) el.value = '';
    };
  }, []);

  const save = async () => {
    if (busy) return;
    const el = fieldRef.current;
    const value = el?.value.trim() ?? '';
    if (!value) return;
    if (el) el.value = '';
    setTyped(false);
    setError('');
    setBusy(true);
    try {
      await saveKey(req.id, k.id, value);
      toast({ text: 'Saved', name: k.label || k.env });
      void answeredHere(triage, item, true);
    } catch (err) {
      setError(said(err));
      void answeredHere(triage, item, false);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <MobileCardHead item={item} overrideActor={req.from_id} />
      <h2 className="ibx-mob-title">{keyRequestTitle(k)}</h2>
      <label className="askcard-field ibx-mob-key-field">
        <span>Key</span>
        <input
          ref={fieldRef}
          type="password"
          autoComplete="off"
          spellCheck={false}
          placeholder={k.format || undefined}
          onChange={(e) => setTyped(!!e.currentTarget.value.trim())}
        />
      </label>
      {k.help_url && (
        <a className="askcard-help" href={k.help_url} target="_blank" rel="noreferrer">
          Where to get one
        </a>
      )}
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
      <DockPortal dock={dock} itemRef={item.item_ref}>
        <Button variant="primary" className="ibx-mob-primary" busy={busy} disabled={!typed || busy} onClick={() => void save()}>
          Save key
        </Button>
      </DockPortal>
    </>
  );
}

function MobileKeyDropRequest({
  item,
  req,
  d,
  triage,
  dock,
}: {
  item: InboxItem;
  req: NeedsYouItem;
  d: NonNullable<NeedsYouItem['key_drop']>;
  triage: Triage;
  dock?: HTMLElement | null;
}) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [kept, setKept] = useState<ReadonlySet<number>>(() => new Set(d.rows.map((r) => r.at)));
  const ticked = d.rows.map((r) => r.at).filter((at) => kept.has(at));
  const name = keysName(d.rows);

  const flip = (i: number, on: boolean) => setKept((was) => (on ? new Set(was).add(i) : new Set([...was].filter((x) => x !== i))));

  const grant = async () => {
    if (!ticked.length || busy) return;
    setError('');
    setBusy(true);
    try {
      const out = await grantKeyDrop(req.id, d.message_id, ticked, d.losses);
      toast(keyDropDone(out));
      void answeredHere(triage, item, true);
    } catch (err) {
      setError(said(err));
      void answeredHere(triage, item, false);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <MobileCardHead item={item} overrideActor={req.from_id} />
      <h2 className="ibx-mob-title">{name}</h2>
      <div className="askcard-rows">
        {d.rows.map((r, i) => (
          <Checkbox
            key={`${r.key}:${i}`}
            checked={kept.has(r.at)}
            onCheckedChange={(on) => flip(r.at, on)}
            label={
              <span>
                <b>{r.key}</b> → {r.tool_name}, {LEVEL[r.level]}, {r.bots.map((b) => b.name).join(', ')}
                {r.replaces && (
                  <span className="askcard-replaces">
                    Replaces {r.replaces.key}
                    {r.replaces.loses.length > 0 && ` (${r.replaces.loses.join(', ')} lose access)`}
                  </span>
                )}
              </span>
            }
          />
        ))}
      </div>
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
      <DockPortal dock={dock} itemRef={item.item_ref}>
        <Button variant="primary" className="ibx-mob-primary" busy={busy} disabled={!ticked.length || busy} onClick={() => void grant()}>
          Grant selected
        </Button>
      </DockPortal>
    </>
  );
}

function MobilePausedRequest({
  item,
  req,
  triage,
  dock,
}: {
  item: InboxItem;
  req: NeedsYouItem;
  triage: Triage;
  dock?: HTMLElement | null;
}) {
  const { bots, task_ids } = pausedOf(req);
  const fix = fixHref(req.href);
  const company = !fix && (bots.length > 1 || req.line === COMPANY_PAUSED);
  const one = !company && bots.length === 1 ? bots[0] : undefined;
  const actor = useQuery({ ...directoryQuery, select: (d) => (one ? d.byId[one] : undefined) }).data;
  const slug = one ? (actor?.slug ?? one.slice(one.indexOf(':') + 1)) : undefined;
  const pause = useQuery({ ...pauseQuery(slug ?? ''), enabled: !!slug });
  const held = useQuery({ ...companyPauseQuery, enabled: company });
  const [resuming, setResuming] = useState(false);

  const runResume = async (work: () => Promise<unknown>) => {
    setResuming(true);
    try {
      const out = await work();
      const ok = !out || typeof out !== 'object' || (out as { ok?: unknown }).ok !== false;
      if (ok) await readNeedsYouAgain();
      void answeredHere(triage, item, ok);
    } catch {
      void answeredHere(triage, item, false);
    } finally {
      setResuming(false);
    }
  };

  const n = task_ids.length;
  const action = company ? (
    held.data?.can_control || resuming ? (
      <Button variant="primary" className="ibx-mob-primary" busy={resuming} onClick={() => void runResume(resumeCompany)}>
        Resume
      </Button>
    ) : null
  ) : (pause.data?.state === 'paused' && pause.data.can_control !== false) || resuming ? (
    <Button
      variant="primary"
      className="ibx-mob-primary"
      busy={resuming}
      onClick={() => void runResume(() => (slug ? run('agents.resume', { slug }, { via: 'click' }) : Promise.resolve(undefined)))}
    >
      Resume
    </Button>
  ) : fix ? (
    <Link className="btn btn-fill ibx-mob-primary" href={fix}>
      Open settings
    </Link>
  ) : one && actor ? (
    <Link className="btn ibx-mob-secondary" href={whoHref(actor)}>
      Open {actor.name}
    </Link>
  ) : null;

  return (
    <>
      <MobileCardHead item={item} overrideActor={requestFrom(req)} />
      <h2 className="ibx-mob-title">{req.line}</h2>
      <p className="ibx-mob-ctx">{n === 1 ? '1 task waits on it' : `${n} tasks wait on it`}</p>
      {company && held.data && !held.data.can_control && <p className="ibx-mob-note">The owner or an admin can resume the company</p>}
      {action && (
        <DockPortal dock={dock} itemRef={item.item_ref}>
          {action}
        </DockPortal>
      )}
    </>
  );
}

function MobileRequestItem({ item, triage, dock }: { item: InboxItem; triage: Triage; dock?: HTMLElement | null }) {
  const req = useQuery({ ...flowQuery, select: (f) => f.requests?.find((r) => r.id === item.needs_id) }).data;
  if (!req) {
    return (
      <>
        <MobileCardHead item={item} />
        <h2 className="ibx-mob-title">{lineOf(item) || item.title}</h2>
      </>
    );
  }
  if (req.kind === 'access' && req.access) return <MobileAccessRequest item={item} req={req} a={req.access} triage={triage} dock={dock} />;
  if (req.kind === 'key' && req.key) return <MobileKeyRequest item={item} req={req} k={req.key} triage={triage} dock={dock} />;
  if (req.kind === 'key_drop' && req.key_drop) return <MobileKeyDropRequest item={item} req={req} d={req.key_drop} triage={triage} dock={dock} />;
  if (req.kind === 'paused') return <MobilePausedRequest item={item} req={req} triage={triage} dock={dock} />;
  return (
    <>
      <MobileCardHead item={item} />
      <h2 className="ibx-mob-title">{req.line || item.title}</h2>
    </>
  );
}

/** Mobile simplified Thread, Mail, or non-inline Task card (normal replies via ReplyBar, comments stay comments). */
function MobileGeneralItem({
  item,
  triage,
  segment,
  onUseInEmail,
}: {
  item: InboxItem;
  triage: Triage;
  segment: 'source' | 'team';
  onUseInEmail?: (text: string) => void;
}) {
  const navigate = useNavigate();
  const eligible = isRewriteEligible(item);
  const [stableRewrite, revealRewrite] = useRevealableRewrite(item, eligible);
  // a summary the reader asked for mid-thread goes above the thread, which stays mounted so their place is kept
  const [revealedKey, setRevealedKey] = useState<string | null>(null);
  const keepThread = item.lane === 'threads' && revealedKey === pendingKey(item);
  const showSide = segment === 'team' && !!item.side?.thread_id;
  const rawTitle = item.lane === 'mail' ? item.subject || item.title || '(no subject)' : item.title;
  const title = stableRewrite ? stableRewrite.ask : rawTitle;
  const line = lineOf(item);
  const href = item.lane === 'tasks' ? nativeHref(item) : undefined;
  const passedBackThread = item.lane === 'threads' && item.passed_from?.waiting && item.thread_id ? item.thread_id : null;

  return (
    <>
      <MobileCardHead item={item} />
      <h2 className="ibx-mob-title">{title}</h2>
      {!showSide && item.lane === 'threads' && revealRewrite && (
        <div className="ibx-mob-inline-act">
          <Button
            variant="quiet"
            onClick={() => {
              setRevealedKey(pendingKey(item));
              revealRewrite();
            }}
          >
            Show summary
          </Button>
        </div>
      )}
      {item.passed_from && (
        <div className="ibx-passed-banner" role="note">
          <Pill>Passed by {item.passed_from.owner_name}</Pill>
          {item.passed_from.waiting && <span className="ibx-passed-wait">Waiting for you to send back</span>}
        </div>
      )}
      {!showSide && keepThread && stableRewrite?.context && <p className="ibx-mob-ctx">{stableRewrite.context}</p>}
      {showSide ? (
        <SideChatBody threadId={item.side!.thread_id} onUseInEmail={item.lane === 'mail' ? onUseInEmail : undefined} />
      ) : stableRewrite && !keepThread ? (
        <>
          {stableRewrite.context && <p className="ibx-mob-ctx">{stableRewrite.context}</p>}
          {item.lane === 'tasks' && href && (
            <div className="ibx-mob-inline-act">
              <Button variant="quiet" onClick={() => void navigate({ href })}>
                {answerLabel(item)}
              </Button>
            </div>
          )}
        </>
      ) : item.lane === 'threads' ? (
        <ThreadBody item={item} />
      ) : item.lane === 'mail' ? (
        <MailBody item={item} />
      ) : (
        <>
          {line && <p className="ibx-mob-ctx">{line}</p>}
          {item.task_id && <TaskRequest task={item.task_id} />}
          {href && (
            <div className="ibx-mob-inline-act">
              <Button variant="quiet" onClick={() => void navigate({ href })}>
                {answerLabel(item)}
              </Button>
            </div>
          )}
        </>
      )}
      {passedBackThread && (
        <div className="ibx-mob-inline-act">
          <Button variant="primary" icon="arrow" onClick={() => void returnToOwner(triage, item, passedBackThread)}>
            Send back
          </Button>
        </div>
      )}
    </>
  );
}

/** Whether a mobile Main Inbox item uses the normal ReplyBar (threads, mail, Team chat, or task comments) rather than
    the approval/request pinned dock. Never renders ReplyBar for key requests or approvals. */
export function mobileUsesReplyBar(item: InboxItem | undefined, segment: 'source' | 'team'): boolean {
  if (!item) return false;
  if (segment === 'team' && item.side?.thread_id) return true;
  if (item.lane === 'mail' || item.lane === 'threads') return true;
  // Tasks: comments stay comments for non-inline tasks; inline asks/holds/requests (including keys) never use ReplyBar.
  return inlineOf(item) === null && !!item.task_id;
}

/** Simplified mobile-only Inbox card (Main section only). Keeps desktop, snoozed, passed, and non-inbox tasks unaffected. */
export function MobileInboxItem({
  item,
  triage,
  dock,
  segment = 'source',
  onSegmentChange,
  onUseInEmail,
}: {
  item: InboxItem;
  triage: Triage;
  dock?: HTMLElement | null;
  segment?: 'source' | 'team';
  onSegmentChange?: (next: 'source' | 'team') => void;
  onUseInEmail?: (text: string) => void;
}) {
  const inline = inlineOf(item);
  const showSide = segment === 'team' && !!item.side?.thread_id;

  return (
    <article className="ibx-card ibx-mob-card" data-lane={item.lane} aria-label={item.title} data-target={`inbox-item:${item.item_ref}`}>
      {item.side && <SideSegment item={item} segment={segment} onSegmentChange={onSegmentChange} />}
      {showSide ? (
        <MobileGeneralItem item={item} triage={triage} segment={segment} onUseInEmail={onUseInEmail} />
      ) : inline === 'ask' ? (
        <MobileAskItem item={item} triage={triage} dock={dock} />
      ) : inline === 'hold' ? (
        <MobileHoldItem item={item} triage={triage} dock={dock} />
      ) : inline === 'request' ? (
        <MobileRequestItem item={item} triage={triage} dock={dock} />
      ) : (
        <MobileGeneralItem item={item} triage={triage} segment={segment} onUseInEmail={onUseInEmail} />
      )}
    </article>
  );
}

const LANE_LABEL = { tasks: 'Task', mail: 'Email', threads: 'Thread' } as const;

/** `More > View details`: exposes the complete original item (unrewritten title, ask, metadata, original body/thread/mail,
    and link to open the native task/thread/email). */
export function MobileDetailsDialog({
  item,
  open,
  onOpenChange,
}: {
  item: InboxItem | undefined;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const detail = useQuery({
    ...taskDetailQuery(item?.task_id),
    enabled: open && !!item && item.lane === 'tasks' && !!item.task_id,
  }).data;
  const requester = useRequester(item ?? ({ item_ref: '', lane: 'tasks', kind: 'task', title: '', line: '', created_at: '', item_version: '', section: 'main', score: 0, pinned: false } as InboxItem));

  if (!item) return null;
  const originalTitle = item.lane === 'mail' ? item.subject || item.title || '(no subject)' : item.title;
  const ask = item.requirement_id && detail ? askOf(detail, item.requirement_id) : null;
  const originalAsk = (ask?.line || lineOf(item) || '').trim();
  const taskRequest = (detail?.request?.text || detail?.body || '').trim();
  const where =
    item.lane === 'tasks'
      ? item.stage_name || detail?.stage?.name || item.pipeline_name || detail?.pipeline?.name
      : item.lane === 'mail'
        ? item.mailbox
        : undefined;
  const href = nativeHref(item);
  const openLabel = item.lane === 'tasks' ? 'Open task ↗' : item.lane === 'mail' ? 'Open email ↗' : 'Open thread ↗';

  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Details" className="ibx-details-dialog">
      <div className="ibx-details-body">
        <p className="ibx-details-title">{originalTitle}</p>
        {originalAsk && originalAsk !== originalTitle && <p className="ibx-details-ask">{originalAsk}</p>}
        <Facts label="Item details">
          <LabelValue label="Type">{LANE_LABEL[item.lane]}</LabelValue>
          {requester.name && <LabelValue label="From">{requester.name}</LabelValue>}
          {where && <LabelValue label={item.lane === 'mail' ? 'Mailbox' : 'Stage'}>{where}</LabelValue>}
          {item.created_at && (
            <LabelValue label="Date">
              <Ago at={item.created_at} />
            </LabelValue>
          )}
        </Facts>
        {taskRequest && <p className="ibx-details-req">{taskRequest}</p>}
        {open && item.lane === 'mail' && <MailBody item={item} />}
        {open && item.lane === 'threads' && <ThreadBody item={item} />}
        {href && (
          <div className="ibx-details-acts">
            <Link className="btn" href={href} onClick={() => onOpenChange(false)}>
              {openLabel}
            </Link>
          </div>
        )}
      </div>
    </Dialog>
  );
}

/** Confirmation dialog for `More > Close task`, preserving optional reason, rule holds, and Undo reopen toast. */
export function MobileCloseTaskDialog({
  item,
  detail,
  triage,
  open,
  onOpenChange,
}: {
  item: InboxItem | undefined;
  detail: TaskData | undefined;
  triage: Triage;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [why, setWhy] = useState('');
  const [closing, setClosing] = useState(false);

  const handleOpenChange = (next: boolean) => {
    if (!next) setWhy('');
    onOpenChange(next);
  };

  const confirmClose = async () => {
    if (!item || !detail || closing) return;
    setClosing(true);
    try {
      const note = why.trim();
      const res = await moveTaskApi(detail.id, 'closed', note || undefined);
      if ('held' in res) {
        toast({ text: res.held.text || 'Held by a company rule' });
        handleOpenChange(false);
        return;
      }
      if (!res.moved) {
        void rereadInbox();
        handleOpenChange(false);
        return;
      }
      toast({
        text: 'Closed',
        action: {
          label: 'Undo',
          run: () =>
            void moveTaskApi(detail.id, 'reopen', 'Undid the close', true).then(
              () => void rereadInbox(),
              (e) => void toast(refusalFor(e, 'Not saved')),
            ),
        },
      });
      handleOpenChange(false);
      void answeredHere(triage, item, true);
    } catch (e) {
      toast(refusalFor(e, 'Not saved'));
    } finally {
      setClosing(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={handleOpenChange}
      title="Close task"
      actions={
        <>
          <Button disabled={closing} onClick={() => handleOpenChange(false)}>
            Cancel
          </Button>
          <Button variant="primary" busy={closing} disabled={closing} onClick={() => void confirmClose()}>
            Close task
          </Button>
        </>
      }
    >
      <Field
        label="Why close? (optional)"
        area
        value={why}
        onValueChange={setWhy}
        placeholder="e.g. not needed any more"
      />
    </Dialog>
  );
}
