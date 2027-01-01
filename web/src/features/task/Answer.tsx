import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { refusalFor, run, useAction } from '@/actions';
import type { TaskRequirement } from '@/api/schema';
import { clock, useAimBox, withFiles } from '@/conversation';
import { meQuery } from '@/data';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { useFollow } from '@/live/follow';
import { askOf, changesAskedOf, decisionName, decisionOf, effectOf, emailOf, failedToast, heldUntil, personOf, reviewOf, sendTitle } from './model';
import { AskCard, Docked, useAnswering, useFlat } from './AskCard';
import { HeldDecision, isRuleReview } from './Held';
import { StoppedDecision } from './Stopped';
import { followSend } from './sending';
import { SNOOZES } from './snoozes';
import { addressesOf, answerKey, decisionShownQuery, snoozeAsk, emailSendQuery, sendStateQuery, type AnswerKey, type BoundAction, type BoundRule, type ShownPage, type TaskData } from './queries';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { ReadFault } from '@/pagekinds';

/* The decision (plan/approvals.html): one box wherever a request waits on the person. It names the thing, who asks and
   what Approve does; Request changes opens one line in it (in a task's Comments, the box below takes the note: "↩ RO:
   changes to Release report"); Approve is the one filled button, bound to exactly what was shown. On a computer it sits at the foot of the task's chat; on a phone it holds the bottom of every tab. */

export interface DecisionProps {
  t: TaskData;
  /** The page's own dock (a phone's bottom); on a computer the box is in the task's chat. */
  dock?: boolean;
  /** Told while "What should change?" is open: the chat's own message box steps aside, so there is one place to type. */
  onAsking?: (asking: boolean) => void;
  /** The email whose tab is open: its own OK is the decision; null on another tab of the task: never an email's OK
      (its preview read counts as showing it); left out, whatever waits first. */
  email?: string | null;
  /** The ask the address names (`?ask=`, a card opened it): that requirement is the decision, off an email tab. */
  requirement?: string;
  /** Under the page or file it decides, whose crumb names it (a computer's preview): one row of buttons, no head. */
  slim?: boolean;
  /** Away from the task (the Inbox), where no tab shows what it decides: an email it sends is shown in the box. */
  preview?: boolean;
  shownPage?: ShownPage;
}

/** The decision while something waits on the person, or "Changes asked" once they asked for changes. An answer is shown
    first, which takes the request away; the box is held through the send, and after a refusal until the task's truth
    is back, so it can still say why. */
export function Decision({ t, dock = false, onAsking, email, requirement, slim = false, preview = false, shownPage }: DecisionProps) {
  const me = useQuery(meQuery).data?.id;
  const [held, setHeld] = useState<{ r: TaskRequirement; sending: boolean } | null>(null);
  const live = requirement && !email ? askOf(t, requirement) : decisionOf(t, email);
  // The truth is back after a refusal: let go (React's "adjust state while rendering").
  if (live && held && !held.sending) setHeld(null);
  const r = held?.sending ? held.r : (live ?? held?.r);
  const asked = r ? null : changesAskedOf(t, me, email);
  // A rule's review asks no OK: what it held waits on the person in the same box (Held.tsx), as a stopped agent's notice
  // waits on its Release (Stopped.tsx). An email tab shows only that email's own decision.
  if (!r && !asked) {
    if (typeof email === 'string') return null;
    if (isRuleReview(t)) return <HeldDecision t={t} dock={dock} />;
    // Only while the notice is open: Tico's own release closes it, and the stream says so before the task is read again.
    return t.stopped_agent && t.status === 'open' ? <StoppedDecision t={t} dock={dock} /> : null;
  }
  const box = r ? (
    <Answer key={`${t.id}:${r.requirement_id}`} t={t} r={r} onAsking={onAsking} slim={slim} preview={preview} shownPage={shownPage} hold={(x, sending = false) => setHeld(x && { r: x, sending })} />
  ) : (
    <Asked t={t} r={asked as TaskRequirement} />
  );
  return <Docked dock={dock}>{box}</Docked>;
}

/** The thing's name and what Approve does: an email is named by who it goes to, read from its own preview, else from
    the task's title while the preview is not read; one held for a later day says when it goes ("Sends Nov 25"). */
function useNamed(t: TaskData, r: TaskRequirement) {
  const send = emailOf(r);
  const mail = useQuery({ ...emailSendQuery(t.id, send ?? ''), enabled: !!send });
  const all = mail.data ? addressesOf(mail.data).to : [];
  const to = all[0] ?? sendTitle(t.title)?.to;
  // The day it is held for, live: the send's shared state (patched from its case's row) once read, an explicit null
  // there when the hold was cleared; else the preview's.
  const state = useQuery({ ...sendStateQuery(send ?? ''), enabled: false }).data;
  const notBefore = state && 'not_before' in state ? state.not_before : mail.data?.not_before;
  const effect = heldUntil(notBefore) ?? effectOf(t, r);
  return { name: decisionName(t, r, to ? personOf(to) : undefined), effect, send, recipients: all.length ? all : to ? [to] : [], files: mail.data?.files ?? [] };
}

/** The email an OK sends, where nothing beside the box shows it: its subject and its words, read from the preview
    Approve binds to (useNamed reads it too). */
function EmailShown({ task, send }: { task: string; send: string }) {
  const mail = useQuery(emailSendQuery(task, send)).data;
  if (!mail) return null;
  return (
    <>
      <p className="askcard-what ap-subj" data-target={`email:${send}#subject`}>{mail.send.subject}</p>
      <div className="chat-ok-body" role="region" aria-label="Email body">
        {mail.body}
      </div>
    </>
  );
}

/** One task the stream follows, for its status alone. */
function Follow({ task }: { task: string }) {
  useFollow({ task });
  return null;
}

/** The second review's state beside the ask. The stream follows each review, so the pill turns as one ends or reopens;
    one filed later arrives with the task's children, read again on the relation's event (live/patch.ts). */
function ReviewPill({ t }: { t: TaskData }) {
  const review = reviewOf(t);
  return (
    <>
      {t.children.filter((c) => c.role === 'review').map((c) => <Follow key={c.id} task={c.id} />)}
      {review && <Pill>{review}</Pill>}
    </>
  );
}

/** The face of who asks: the agent that asked, else whoever has the task. */
const askerOf = (t: TaskData, r: TaskRequirement) => r.asked_by ?? t.owner_id;

interface AnswerProps {
  t: TaskData;
  r: TaskRequirement;
  onAsking?: (asking: boolean) => void;
  /** Told which requirement is being answered (`sending` while it is sent), and null once the answer is taken. */
  hold?: (r: TaskRequirement | null, sending?: boolean) => void;
  /** One row under the thing it decides (DecisionProps.slim). */
  slim?: boolean;
  /** The email it sends, shown in the box (DecisionProps.preview). */
  preview?: boolean;
  shownPage?: ShownPage;
}

/** Snooze's choices as the toast says them: a day for the first two, a stretch for the others. */
const SNOOZED: Record<string, string> = { Tomorrow: 'until tomorrow', 'Next week': 'until next week', 'In two weeks': 'for two weeks', 'In a month': 'for a month' };

/** The decision itself: the thing's name, who asks, what Approve does, then Snooze, Close, Request changes and Approve.
    Slim: the row alone, Snooze and Close as icons at its start, saying only Changed. */
export function Answer({ t, r, onAsking, hold, slim = false, preview: showMail = false, shownPage }: AnswerProps) {
  const approve = useAction('task.approve');
  const request = useAction('task.requestChanges');
  const closing = useAction('task.move');
  const { error, here, refused, moveOn, start } = useAnswering();
  const shown = useQuery(decisionShownQuery(t.id, r.requirement_id, t.version, emailOf(r), !!r.shows?.some((s) => s.startsWith('outbound:'))));
  const { name, effect, send, recipients, files } = useNamed(t, r);
  // Request changes and Close each open one line in the card: which one is open, if any.
  const [open, setOpen] = useState<'changes' | 'close' | null>(null);
  const asking = open === 'changes';
  const setAsking = (on: boolean) => setOpen(on ? 'changes' : null);
  const [why, setWhy] = useState('');
  const closeAsk = () => {
    setWhy('');
    setOpen('close');
  };
  const [snoozing, setSnoozing] = useState(false);
  const [note, setNote] = useState('');
  const picker = useRef<HTMLInputElement>(null);
  const [attachments, setAttachments] = useState<File[]>([]);
  const addFiles = (picked: File[]) => setAttachments(withFiles(attachments, picked));
  const [askedOn, setAskedOn] = useState<AnswerKey | undefined>(undefined);
  const may = (v: 'ok' | 'no') => r.may.includes(v);
  const busy = approve.pending || request.pending || closing.pending || snoozing;
  // in a task's Comments: Request changes aims the box below at the note
  const aimBox = useAimBox();
  // in a sheet whose row holds the buttons (the Inbox): Close at its start, the answers at its end; on a phone Close is
  // an icon there, so the row fits one line at the thumb
  const flat = useFlat();
  const phone = useCards();

  // What Approve binds to, and what the person first saw: when it moves while the box is open, it says Changed.
  const preview = shown.data;
  const drawn = answerKey(r, t.visit_id, shownPage);
  const ready = preview?.complete === true && !shown.isPlaceholderData && (r.kind !== 'page' || !!drawn);
  const key = ready ? (preview.hash ?? drawn?.page_version ?? '') : null;
  const [seen, setSeen] = useState<string | null>(null);
  if (key !== null && seen === null) setSeen(key);
  const changed = key !== null && seen !== null && key !== seen;
  // A refusal, or what Approve binds to did not load: said in place of what Approve does, never over it.
  const fault = !!error || shown.isError || (preview?.complete === false && !shown.isPlaceholderData);
  // Close only on a stage's own OK, about the task itself: an OK bound to one thing (an email, a letter, a webhook, a rule,
  // an action) has a grant, and closing the task is not its answer. Shown to whoever the server would let close it.
  const mayClose = t.can_close && t.status === 'open' && !send;
  const closable = mayClose && ready && preview?.stage === true;
  // Until that is read, its place in the sheet's row is kept: come late, it would wrap the row and move what is under it.
  // Not for an ask that names what it shows: that OK is bound to it, and Close never comes.
  const closeKept = mayClose && !r.shows?.length && flat && !phone && !slim && shown.isPending;

  useEffect(() => {
    if (!open) return;
    onAsking?.(true);
    return () => onAsking?.(false);
  }, [open, onAsking]);

  const onApprove = async () => {
    start(t.id, r.requirement_id);
    setSeen(key);
    hold?.(r, true);
    const res = await approve.run({ task: t.id, requirement: r.requirement_id, shown: preview?.hash ?? null, ...(drawn && { key: drawn }) });
    hold?.(res.ok ? null : r);
    if (!res.ok) {
      // What Approve is bound to moved under the person: read it again, say Changed, and wait for a new press. A page
      // has no hash to say Changed by, so its refusal says the server's reason (open the newer version).
      if (res.error?.startsWith('task_changed') && here.current && preview?.hash) return void shown.refetch();
      return refused(res);
    }
    // The answer to take back: a plain answer names it; an OK bound to what was shown leaves it on the task's request.
    const out = res.out as { answer_id?: string; task?: TaskData } | undefined;
    const answer = out?.answer_id ?? out?.task?.to_leave?.find((x) => x.requirement_id === r.requirement_id)?.answer?.id;
    // An email: the toast follows it through its undo window until it has gone.
    if (send) followSend({ send, to: recipients, task: t.id, answer });
    else
      toast({
        text: 'Approved',
        name,
        ...(answer && {
          action: {
            label: 'Undo',
            run: () => void run('task.undoAnswer', { task: t.id, answer }, { via: 'click' }).then((u) => (u.ok ? undefined : toast(failedToast(u)))),
          },
        }),
      });
    moveOn();
  };

  // the note, asked on the version and visit shown when Request changes was pressed (`on`): whether it was taken
  const askChanges = async (text: string, on: AnswerKey | undefined, files?: File[]): Promise<boolean> => {
    start(t.id, r.requirement_id);
    hold?.(r, true);
    const res = await request.run({ task: t.id, requirement: r.requirement_id, note: text, files, ...(on && { key: on }) });
    hold?.(res.ok ? null : r);
    if (!res.ok) {
      refused(res);
      return false;
    }
    moveOn();
    return true;
  };

  const onSend = async () => {
    if (!(await askChanges(note, askedOn, attachments))) return;
    setAsking(false);
    setAttachments([]);
    setNote('');
  };

  // Close: the task ends here, with the person's note when they gave one. No answer is sent, so its owner is asked to
  // rewrite nothing; Undo reopens it in the stage it left, the same OK waiting again.
  const onClose = async () => {
    start(t.id, r.requirement_id);
    hold?.(r, true);
    const note = why.trim();
    const res = await closing.run({ task: t.id, to: 'closed', ...(note && { why: note }) });
    hold?.(res.ok ? null : r);
    if (!res.ok) return refused(res);
    toast({
      text: 'Closed',
      name,
      action: {
        label: 'Undo',
        run: () => void run('task.move', { task: t.id, to: 'reopen', why: 'Undid the close', undo: true }, { via: 'click' }).then((u) => (u.ok ? undefined : toast(failedToast(u)))),
      },
    });
    setOpen(null);
    setWhy('');
    moveOn();
  };

  // Snooze: this one ask leaves the person's own Needs you until then. The task, its stage and its owner stay as they are.
  const onSnooze = async (label: string, until: string) => {
    start(t.id, r.requirement_id);
    setSnoozing(true);
    try {
      await snoozeAsk(t.id, r.requirement_id, t.visit_id ?? '', until);
    } catch (e) {
      setSnoozing(false);
      const failure = refusalFor(e, 'Couldn’t snooze it. Try again.');
      return refused({ error: `snooze_failed: ${failure.name ?? failure.text}` });
    }
    setSnoozing(false);
    toast({ text: `Snoozed ${SNOOZED[label] ?? ''}`.trim(), name });
    moveOn();
  };

  return (
    <AskCard
      name={name}
      note={!fault && (changed ? 'Changed' : effect)}
      slim={slim}
      who={askerOf(t, r)}
      pill={<ReviewPill t={t} />}
      asking={!!open}
      target={`task-answer:${t.id}`}
      actions={
        open === 'close' ? (
          <>
            <Button disabled={closing.pending} onClick={() => setOpen(null)}>
              Cancel
            </Button>
            <Button variant="primary" busy={closing.pending} disabled={closing.pending} onClick={() => onClose()}>
              Close task
            </Button>
          </>
        ) : asking ? (
          <>
            <IconButton icon="attach" label="Attach a file" className="askcard-icon" disabled={request.pending} onClick={() => picker.current?.click()} />
            <Button disabled={request.pending} onClick={() => { setAttachments([]); setAsking(false); }}>
              Cancel
            </Button>
            <Button variant="primary" busy={request.pending} disabled={!note.trim() || request.pending} onClick={() => onSend()}>
              Send
            </Button>
          </>
        ) : (
          <>
            {t.visit_id && !showMail && (
              <Menu
                align="start"
                trigger={
                  slim ? (
                    <IconButton icon="clock" label="Snooze" quiet className="askcard-icon" disabled={busy} />
                  ) : (
                    <Button variant="quiet" disabled={busy}>
                      Snooze
                    </Button>
                  )
                }
              >
                {SNOOZES.map(({ label, until }) => (
                  <MenuItem key={label} label={label} onSelect={() => void onSnooze(label, until())} />
                ))}
              </Menu>
            )}
            {closeKept && (
              <Button variant="quiet" disabled aria-hidden style={{ visibility: 'hidden' }}>
                Close
              </Button>
            )}
            {closable &&
              (slim || (flat && phone) ? (
                <IconButton icon="close" label="Close" quiet={slim} className="askcard-icon" disabled={busy} onClick={closeAsk} />
              ) : (
                <Button variant="quiet" disabled={busy} onClick={closeAsk}>
                  Close
                </Button>
              ))}
            {flat && !slim && <span className="grow" />}
            {slim && (
              <>
                <span className="grow" />
                {/* the crumb over it names the thing and its version: only Changed is said here */}
                {!fault && changed && <span className="askcard-note">Changed</span>}
                <ReviewPill t={t} />
              </>
            )}
            {may('no') && (
              <Button
                disabled={busy}
                onClick={() => {
                  const on = drawn;
                  if (aimBox)
                    return aimBox(
                      {
                        key: `changes:${r.requirement_id}`,
                        who: askerOf(t, r) ?? '',
                        words: `changes to ${name}`,
                        label: 'What should change?',
                        // its note's draft is this approval's as shown now: a newer version or visit starts a new one
                        changes: { requirement: r.requirement_id, ...(on && { on }), pin: on ? `${on.page_version}/${on.visit_id ?? ''}` : (t.visit_id ?? '') },
                      },
                      (text, files) => askChanges(text, on, files),
                    );
                  setAskedOn(on);
                  setAsking(true);
                }}
              >
                Request changes
              </Button>
            )}
            {may('ok') && (
              <Button variant="primary" busy={approve.pending} disabled={busy || !ready} onClick={() => onApprove()}>
                Approve
              </Button>
            )}
          </>
        )
      }
      error={
        fault && (
          <>
            {error ||
              (shown.isError ? (
                <ReadFault what="Part of it" reads={[shown]} inline />
              ) : (
                <>
                  Part of it did not load
                  <Button variant="quiet" onClick={() => shown.refetch()}>
                    Try again
                  </Button>
                </>
              ))}
          </>
        )
      }
    >
      {!open && showMail && send && <EmailShown task={t.id} send={send} />}
      {!open && preview?.rule && <RuleShown rule={preview.rule} />}
      {!open && preview?.action && <ActionShown action={preview.action} />}
      {!open && files.length > 0 && (
        <span className="askcard-files">
          {files.map((f) => (
            <span key={f.part} className="file">
              <Icon name="file" />
              <span>{f.name}</span>
              {f.archived && <em>Archived</em>}
            </span>
          ))}
        </span>
      )}
      {asking && (
        <>
          <label className="askcard-field">
            <span>What should change?</span>
            <textarea
              rows={2}
              maxLength={4000}
              autoFocus
              readOnly={request.pending}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              onPaste={(e) => {
                if (!request.pending && e.clipboardData.files.length) {
                  e.preventDefault();
                  addFiles([...e.clipboardData.files]);
                }
              }}
            />
          </label>
          <input
            ref={picker}
            hidden
            type="file"
            multiple
            disabled={request.pending}
            onChange={(e) => {
              addFiles([...(e.target.files ?? [])]);
              e.target.value = '';
            }}
          />
          {attachments.length > 0 && (
            <div className="askcard-attachments">
              {attachments.map((file, i) => (
                <button type="button" key={i} disabled={request.pending} aria-label={`Remove ${file.name}`} onClick={() => setAttachments(attachments.filter((_, j) => j !== i))}>
                  <Icon name="file" />
                  <span>{file.name}</span>
                  <Icon name="close" />
                </button>
              ))}
            </div>
          )}
        </>
      )}
      {open === 'close' && (
        <label className="askcard-field">
          <span>Why close? (optional)</span>
          <textarea rows={2} maxLength={2000} autoFocus placeholder="e.g. not needed any more" value={why} onChange={(e) => setWhy(e.target.value)} />
        </label>
      )}
    </AskCard>
  );
}

const names = (s: { groups?: { id: string; name?: string }[]; bots?: { id: string; name?: string }[]; people?: { id: string; name?: string }[] }) =>
  [...(s.groups ?? []), ...(s.bots ?? []), ...(s.people ?? [])].map((x) => x.name || x.id);
const BROKEN_WORDS = { block: 'Stop', escalate: 'Ask first', warn: 'Ask: block or not' } as const;

/** The rule a rule's OK adds, exactly as it was asked: its words and every field that decides what it stops. */
export function RuleShown({ rule }: { rule: BoundRule }) {
  // each part of Who on its own: Everyone does not hide the names
  const who = [
    ...(rule.who.everyone ? ['Everyone'] : []),
    ...(rule.who.all_bots ? ['Every agent'] : []),
    ...names(rule.who),
  ];
  const withWho = names(rule.with);
  const c = rule.exact_check;
  return (
    <div className="askcard-rule" data-target={`rule:${rule.rule}`}>
      <p className="t-read">{rule.text}</p>
      <Facts label="The rule">
        <LabelValue label="Who">{who.join(', ') || 'No one'}</LabelValue>
        <LabelValue label="With">{withWho.join(', ') || 'Anyone'}</LabelValue>
        <LabelValue label="Where">{rule.where.join(', ') || 'Everywhere'}</LabelValue>
        <LabelValue label="If broken">{BROKEN_WORDS[rule.if_broken]}</LabelValue>
        {/* a named reviewer decides its holds whatever If broken says, so it is shown whenever there is one */}
        {(rule.reviewer || rule.if_broken === 'escalate') && <LabelValue label="Ask">{rule.reviewer?.name || rule.reviewer?.id || 'Manager'}</LabelValue>}
        <LabelValue label="Checked exactly">
          {!c ? (
            'No'
          ) : c.kind === 'max_usd' ? (
            `${c.action}: ${c.field} at most $${c.max_usd}`
          ) : (
            <>
              {`${c.action}: ${c.field} only`}
              {/* one item per allowed value, so a value holding a comma never reads as two */}
              <ul className="askcard-values">
                {c.values.map((v, i) => (
                  <li key={i}>{v}</li>
                ))}
              </ul>
            </>
          )}
        </LabelValue>
      </Facts>
    </div>
  );
}

const PAYLOAD_LABELS: Record<string, string> = { to: 'Status', body: 'Text' };

/** The outbound action an OK lets go, exactly as it was asked: where it goes, what it does, and its payload's words. */
export function ActionShown({ action }: { action: BoundAction }) {
  // The site an action is for (Jira's) is shown with its destination: `HM-12` alone does not say which Jira.
  const { site, ...rest } = action.payload;
  const fields = Object.entries(rest).map(([k, v]) => [k, typeof v === 'string' ? v : JSON.stringify(v)] as const);
  return (
    <div className="askcard-rule" data-target={`outbound:${action.channel}`}>
      <Facts label="The action">
        <LabelValue label="Channel">{action.channel}</LabelValue>
        <LabelValue label="Action">{action.operation}</LabelValue>
        <LabelValue label="Where">{typeof site === 'string' && site ? `${site} ${action.destination}` : action.destination}</LabelValue>
        {fields.map(([k, v]) => (
          <LabelValue key={k} label={PAYLOAD_LABELS[k] ?? k}>
            <span className="askcard-text">{v}</span>
          </LabelValue>
        ))}
      </Facts>
    </div>
  );
}

/** Changes asked: the request waits on the agent's new version, and is out of the person's Needs you until then. */
export function Asked({ t, r }: { t: TaskData; r: TaskRequirement }) {
  const { name } = useNamed(t, r);
  const at = clock(r.answer?.at);
  return <AskCard name={name} note={at ? `Changes asked, ${at}` : 'Changes asked'} who={askerOf(t, r)} asked target={`task-answer:${t.id}`} />;
}
