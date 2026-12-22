/* A bot's owner-confirmed mail setup (backend/modules/channels/mail/mail_setup.py; Product spec "One owner-confirmed
   setup for a bot's mailbox and sending"): the Confirm card a person sees in their chat when Agent Ops prepared one,
   and "Current setup", with History and Revoke, on the bot's Settings and the mailbox's page.

   The card reads the setup with the reader's own rights and says each setting "before → after", what it keeps as it
   is, its end date and who still has to confirm. Confirm sends the content hash it showed, so a setup that changed
   since is refused; only the person's own click confirms (the actions are kept from Tico, and the server refuses any
   other way in). A refusal, or a part that failed to apply, is said on the card. */
import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { useAction } from '@/actions';
import { useActorIdentity } from '@/data';
import { Button } from '@/kit/Button';
import { ConfirmCard, type ConfirmStep } from '@/kit/ConfirmCard';
import { Dialog } from '@/kit/Dialog';
import { Facts } from '@/kit/LabelValue';
import { Dot } from '@/tico/dot';
import { Verb } from './parts';
import './mail-setup.css';
import { botMailSetupsQuery, mailboxMailSetupsQuery, mailSetupQuery, type MailSetup, type MailSetupEvent, type MailSetupLine } from './queries';

/* ---------------------------------------------------------------- words */

const SETTING: Record<string, string> = {
  access: 'Mailbox access',
  mode: 'Sending',
  what: 'What it may send',
  to: 'To',
  daily_cap: 'Daily cap (bot)',
  max_outside_recipients: 'Outside recipients per email',
  pacing_seconds: 'Wait between sends',
  undo_seconds: 'Undo window',
  ask_new_address: 'Ask before a new address',
  ask_attachments: 'Ask before attachments',
  ask_many_recipients: 'Ask before many recipients',
  ask_outside_cc: 'Ask before an outside Cc',
  ask_legal_money: 'Ask on legal or money',
  ask_lint: 'Ask when a check flags it',
  second_review: 'Second review',
  blocked_recipients: 'Blocked recipients',
  owner_handles: 'Handled by their owner',
  who_can_ok: 'Who can OK',
  approvers: 'Approvers',
};

const VALUE: Record<string, string> = {
  none: 'None',
  read: 'Read',
  read_write: 'Read and write',
  never: 'Never',
  ask_first: 'Ask first',
  on_their_own: 'On its own',
  replies_only: 'Replies only',
  replies_and_new: 'Replies and new',
  anyone: 'Anyone',
  known_addresses: 'Known addresses',
  internal: 'Inside the company',
  bot_managers: "The bot's managers",
  inbox_admins: 'Inbox admins',
  named_people: 'Named people',
};

export const settingWord = (key: string) => SETTING[key] ?? key.replace(/_/g, ' ');

/** One value in words: "Read and write", "20", "2 minutes", "Yes", "2 addresses". */
export function valueWord(key: string, v: unknown): string {
  if (v === null || v === undefined) return 'Not set';
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  if (Array.isArray(v)) return v.length ? v.join(', ') : 'None';
  if (typeof v === 'number') {
    if (key.endsWith('_seconds')) return v === 0 ? 'None' : v % 60 === 0 ? `${v / 60} minute${v === 60 ? '' : 's'}` : `${v} seconds`;
    return v.toLocaleString('en-US');
  }
  const s = String(v);
  return VALUE[s] ?? s;
}

const day = (at: string) => new Date(at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });

/** A Never above the bot, by where it is set: "company" or the inbox's scope. */
const neverWord = (scope: string) => (scope === 'company' ? 'the company' : 'this inbox');

/** What a setup keeps as it is, in one sentence, or null. */
export function keptWords(s: Pick<MailSetup, 'kept'>): string {
  const k = s.kept;
  const parts = [
    k.waiting_sends > 0 ? `${k.waiting_sends} ${k.waiting_sends === 1 ? 'send' : 'sends'} waiting to send` : 'sends waiting to send',
    k.blocked_recipients > 0 ? `${k.blocked_recipients} blocked ${k.blocked_recipients === 1 ? 'recipient' : 'recipients'}` : 'blocked recipients',
    k.never ? `the Never set by ${neverWord(k.never)}` : 'Never rules above the bot',
  ];
  return `Kept as they are: ${parts.join(', ')}.`;
}

const PART: Record<string, string> = { access: 'mailbox access', policy: 'sending' };

/** Who still has to confirm, or who did: "Still to confirm: sending, by a person who manages Outreach." */
export function partsWords(s: Pick<MailSetup, 'parts'>, name: (actor: string) => string): string {
  const left = s.parts.filter((p) => !p.confirmed_by);
  const done = s.parts.filter((p) => p.confirmed_by);
  const said = done.map((p) => `${PART[p.part] ?? p.part} confirmed by ${name(p.confirmed_by!)}`);
  if (left.length) said.push(`Still to confirm: ${left.map((p) => `${PART[p.part] ?? p.part}, by ${p.who_can}`).join('; ')}`);
  return said.join('. ') + '.';
}

const endsWords = (s: Pick<MailSetup, 'ends_at'>) => (s.ends_at ? `Ends ${day(s.ends_at)}, or when it is revoked.` : 'No end date: until it is revoked.');

/** How a finished setup reads: the outcome, and for a failure which value failed. */
export function stateWords(s: Pick<MailSetup, 'state' | 'result'>, name: (actor: string) => string, endedBy: string | null): string {
  const r = s.result ?? {};
  switch (s.state) {
    case 'active':
      return 'Set up: it applies now.';
    case 'declined':
      return endedBy ? `Declined by ${name(endedBy)}. Nothing changed.` : 'Declined. Nothing changed.';
    case 'voided':
      return `No longer valid${r.why ? ` (${r.why})` : ''}. Nothing changed; Agent Ops prepares it again.`;
    case 'failed':
      return `Not applied: ${r.value ? (PART[r.value] ?? settingWord(r.value)) : 'a value'} failed${r.why ? ` (${r.why})` : ''}. Nothing changed.`;
    case 'revoked':
      return endedBy ? `Revoked by ${name(endedBy)}.` : 'Revoked.';
    case 'expired':
      return 'Ended on its end date.';
    default:
      return s.state;
  }
}

const APPROVAL_CHOICES = new Set(['who_can_ok', 'approvers', 'owner_handles']);

/** What a revoke restored or left in place. */
export function undoWords(r: MailSetup['result']): string {
  if (!r) return '';
  const list = (keys?: string[]) => (keys ?? []).map(settingWord).join(', ');
  const kept = r.kept_looser ?? [];
  const tighter = kept.filter((key) => !APPROVAL_CHOICES.has(key));
  const choices = kept.filter((key) => APPROVAL_CHOICES.has(key));
  const said = [];
  if (r.restored?.length) said.push(`Put back: ${list(r.restored)}.`);
  if (r.changed_since?.length) said.push(`Left as changed since: ${list(r.changed_since)}.`);
  if (tighter.length) said.push(`Kept tighter: ${list(tighter)}.`);
  if (choices.length) said.push(`Approval settings left in place: ${list(choices)}.`);
  return said.join(' ');
}

function Name({ actor }: { actor: string }) {
  const who = useActorIdentity(actor);
  return <>{who?.name ?? actor.replace(/^(bot|human):/, '')}</>;
}

function useNamer(s: MailSetup | undefined) {
  const bot = useActorIdentity(s ? `bot:${s.bot}` : null);
  const preparer = useActorIdentity(s?.prepared_by ?? null);
  const requester = useActorIdentity(s?.requested_by ?? null);
  const ender = useActorIdentity(s?.ended_by ?? null);
  const c1 = useActorIdentity(s?.parts[0]?.confirmed_by ?? null);
  const c2 = useActorIdentity(s?.parts[1]?.confirmed_by ?? null);
  const known = new Map<string, string>();
  for (const [id, who] of [
    [s ? `bot:${s.bot}` : '', bot],
    [s?.prepared_by ?? '', preparer],
    [s?.requested_by ?? '', requester],
    [s?.ended_by ?? '', ender],
    [s?.parts[0]?.confirmed_by ?? '', c1],
    [s?.parts[1]?.confirmed_by ?? '', c2],
  ] as const) {
    if (id && who?.name) known.set(id, who.name);
  }
  return (actor: string) => known.get(actor) ?? known.get(`bot:${actor}`) ?? actor.replace(/^(bot|human):/, '');
}

/** One line of the card: the setting as it applies, before → after. When a setting above the bot keeps it (a company
    Never, a lower cap), what it saves on the bot's own layer is said beside it, so the person confirms what is saved. */
const lineStep =
  (s: Pick<MailSetup, 'policy'>) =>
  (l: MailSetupLine): ConfirmStep => {
    const saved = l.setting === 'access' ? undefined : s.policy?.[l.setting];
    const applies = `${valueWord(l.setting, l.before)} → ${valueWord(l.setting, l.after)}`;
    const differs = saved && (saved.after !== l.after || (saved.before ?? l.before) !== l.before);
    const said = differs ? `. Saved for this bot: ${saved.before == null ? 'Not set' : valueWord(l.setting, saved.before)} → ${valueWord(l.setting, saved.after)}; a setting above the bot decides.` : '';
    return { icon: l.setting === 'access' ? 'lock' : 'send', title: settingWord(l.setting), detail: applies + said };
  };

/* ---------------------------------------------------------------- the Confirm card */

/** The Confirm card for one setup, in the chat of the person it asks (a message's `refs.shows: ["mail_setup:<id>"]`).
    Someone who may not read it sees nothing. */
export function MailSetupCard({ id }: { id: string }) {
  const q = useQuery({ ...mailSetupQuery(id), retry: false });
  const s = q.data;
  const name = useNamer(s);
  const yes = useAction('settings.confirmMailSetup');
  const no = useAction('settings.declineMailSetup');
  const [said, setSaid] = useState<string | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  if (!s) return null;
  const bot = name(s.bot);
  const target = `mail-setup:${s.id}`;
  if (s.state !== 'proposed') {
    return (
      <div data-target={target}>
        <p className="ask-said">
          {bot} on {s.mailbox}: {stateWords(s, name, s.ended_by)}
        </p>
        {(s.state === 'revoked' || s.state === 'expired') && <Verb onClick={() => setHistoryOpen(true)}>History</Verb>}
        {historyOpen && <History id={id} onClose={() => setHistoryOpen(false)} />}
      </div>
    );
  }
  const answer = (r: { ok: boolean; why?: string; error?: string }) => setSaid(r.ok ? null : (r.why ?? r.error ?? 'Not done'));
  const steps: ConfirmStep[] = [
    ...s.lines.map(lineStep(s)),
    ...(s.never_stays ? [{ icon: 'alert' as const, title: 'Sending stays Never', detail: `A Never set by ${neverWord(s.kept.never ?? 'company')} wins over this setup.` }] : []),
    { icon: 'check', title: keptWords(s) },
    { icon: 'calendar', title: endsWords(s) },
  ];
  const prepared = s.prepared_by === s.requested_by ? `Prepared by ${name(s.prepared_by)}.` : `Prepared by ${name(s.prepared_by)} at ${name(s.requested_by)}'s request.`;
  return (
    <div data-target={target}>
      <ConfirmCard
        mark={<Dot state="wait" size={12} />}
        question={`Set up ${bot} on ${s.mailbox}?`}
        steps={steps}
        note={`${prepared} Nothing changes until it is confirmed. ${partsWords(s, name)}`}
        act="Confirm setup"
        notNow="Decline"
        busy={yes.pending || no.pending}
        onAct={() => yes.run({ setup: s.id, sha: s.content_sha256 }).then(answer)}
        onNotNow={() => no.run({ setup: s.id }).then(answer)}
      />
      {said && (
        <p className="ask-said" role="alert">
          {said}
        </p>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- Current setup */

/** "Read and write · Replies and new · Known addresses · 20 a day": what the setup set, after. */
export function summaryWords(s: Pick<MailSetup, 'lines'>): string {
  return s.lines.map((l) => (l.setting === 'daily_cap' ? `${valueWord(l.setting, l.after)} a day` : `${settingWord(l.setting)}: ${valueWord(l.setting, l.after)}`)).join(' · ');
}

function confirmedWords(s: MailSetup, name: (a: string) => string): string {
  const by = [...new Set(s.parts.map((p) => p.confirmed_by).filter((a): a is string => !!a))].map(name).join(' and ');
  const on = s.applied_at ? ` on ${day(s.applied_at)}` : '';
  return `Confirmed by ${by || 'nobody yet'}${on}, prepared by ${name(s.prepared_by)}. ${endsWords(s)}`;
}

type Open = { kind: 'history' | 'revoke'; s: MailSetup } | null;

function OneSetup({ s, onMailbox, onOpen }: { s: MailSetup; onMailbox: boolean; onOpen: (o: Open) => void }) {
  const name = useNamer(s);
  const live = s.state === 'active';
  // On the mailbox's page the line names the bot; on the bot's Settings, the mailbox.
  const label = onMailbox ? `${name(s.bot)}'s setup` : 'Mail setup';
  const first = live ? confirmedWords(s, name) : `Waiting for confirm. Prepared by ${name(s.prepared_by)}. ${partsWords(s, name)}`;
  return (
    <div className="fact setup-line" data-target={`mail-setup:${s.id}`}>
      <span>{label}</span>
      <span className="fact-v setup-v">
        <span className="setup-words">
          <span>{onMailbox ? first : `${s.mailbox}. ${first}`}</span>
          <span>{summaryWords(s)}</span>
        </span>
        <Verb onClick={() => onOpen({ kind: 'history', s })}>History</Verb>
        {live && <Verb onClick={() => onOpen({ kind: 'revoke', s })}>Revoke</Verb>}
      </span>
    </div>
  );
}

/** A bot's current setups (one per mailbox, active or waiting for confirm), or a mailbox's (`mailbox`: its id; its
    page names the bot on each line, and lists a setup that grants the bot no access as well). Shows nothing when there
    are none, or when the reader may not read them. A dialog it opened stays open after its setup leaves the list (a
    revoke): what Revoke did is read until Done. */
export function CurrentSetup({ bot, mailbox }: { bot?: string; mailbox?: string }) {
  const q = useQuery({ ...(mailbox ? mailboxMailSetupsQuery(mailbox) : botMailSetupsQuery(bot ?? '')), retry: false, enabled: !!(mailbox || bot) });
  const [open, setOpen] = useState<Open>(null);
  const setups = q.data ?? [];
  const close = () => setOpen(null);
  return (
    <>
      {setups.length > 0 && (
        <Facts label="Current setup">
          {setups.map((s) => (
            <OneSetup key={s.id} s={s} onMailbox={!!mailbox} onOpen={setOpen} />
          ))}
        </Facts>
      )}
      {open?.kind === 'history' && <History id={open.s.id} onClose={close} />}
      {open?.kind === 'revoke' && <Revoke s={open.s} onClose={close} />}
    </>
  );
}

const EVENT: Record<string, string> = {
  proposed: 'Prepared',
  confirmed: 'Confirmed',
  refused: 'Refused',
  applied: 'Applied',
  failed: 'Failed',
  voided: 'Voided',
  declined: 'Declined',
  revoked: 'Revoked',
  expired: 'Expired',
};

function EventRow({ e }: { e: MailSetupEvent }) {
  const a = e.after ?? {};
  const what = EVENT[a.event ?? ''] ?? a.event ?? 'Changed';
  const detail = a.event === 'revoked' || a.event === 'expired' ? undoWords(a) : a.why ? a.why : a.value ? settingWord(a.value) : '';
  return (
    <li>
      <b>
        {what}
        {e.actor && e.actor !== 'system' && (
          <>
            {' by '}
            <Name actor={e.actor} />
          </>
        )}
      </b>
      <span>
        {' · '}
        {new Date(e.created_at).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', timeZone: 'UTC' })} UTC
        {detail && ` · ${detail}`}
      </span>
    </li>
  );
}

function History({ id, onClose }: { id: string; onClose: () => void }) {
  const q = useQuery(mailSetupQuery(id));
  const events = q.data?.history ?? [];
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()} title="History">
      {q.data && !q.data.history && <p>Only the people who may confirm or revoke it read its history.</p>}
      <ul className="setup-history">
        {events.map((e) => (
          <EventRow key={e.id} e={e} />
        ))}
      </ul>
    </Dialog>
  );
}

function Revoke({ s, onClose }: { s: MailSetup; onClose: () => void }) {
  const name = useNamer(s);
  const go = useAction('settings.revokeMailSetup');
  const [done, setDone] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Revoke ${name(s.bot)}'s setup for ${s.mailbox}?`}
      description="What it set goes back to what was there before, never looser than now. Anything changed by hand since is left and named."
      actions={
        done === null ? (
          <>
            <Button onClick={onClose} disabled={go.pending}>
              Cancel
            </Button>
            <Button
              variant="primary"
              busy={go.pending}
              onClick={() =>
                void go.run({ setup: s.id }).then((r) => {
                  if (!r.ok) return setSaid(r.why ?? r.error ?? 'Not revoked');
                  setDone(undoWords((r.out as MailSetup | undefined)?.result ?? null) || 'Revoked.');
                })
              }
            >
              Revoke
            </Button>
          </>
        ) : (
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        )
      }
    >
      {done !== null && <p role="status">Revoked. {done}</p>}
      {said && <p role="alert">{said}</p>}
    </Dialog>
  );
}
