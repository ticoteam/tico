/* An owner's mandate for one bot's mailbox setup (backend/modules/channels/mail/mail_mandate.py): the card the owner
   signs in their chat, and the line on the bot's Settings and the mailbox's page with its limits, end, uses and Revoke.

   The card says every limit the server enforces and sends the content hash it showed, so a mandate that changed since
   is refused. A person signs with its button, or by replying yes to the message it is in; only their own click declines or
   revokes one. */
import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { useAction } from '@/actions';
import { ApiError } from '@/api/client';
import { useActorIdentity } from '@/data';
import { Button } from '@/kit/Button';
import { ConfirmCard, type ConfirmStep } from '@/kit/ConfirmCard';
import { Dialog } from '@/kit/Dialog';
import { Facts } from '@/kit/LabelValue';
import { ReadFault } from '@/pagekinds';
import { Dot } from '@/tico/dot';
import { settingWord, shortDay, valueWord } from './mailWords';
import './mail-setup.css';
import { Verb } from './parts';
import { mailMandateQuery, mailMandatesQuery, type MailMandate } from './queries';

/** One limit in words: "Up to Read and write", "Ask first or tighter", "Up to 20 a day". */
export function limitWord({ setting, limit }: MailMandate['limits'][number]): string {
  const value = valueWord(setting, limit);
  if (setting === 'to' || (setting === 'mode' && limit !== 'on_their_own')) return `${value} or tighter`;
  return `Up to ${value}${setting === 'daily_cap' ? ' a day' : ''}`;
}

const PART: Record<string, string> = { access: 'mailbox access', policy: 'sending' };

function useNames(m: MailMandate | undefined) {
  const known = new Map<string, string>();
  const ids = [m ? `bot:${m.bot}` : null, m ? `bot:${m.agent}` : null, m?.parts[0]?.signed_by ?? null, m?.parts[1]?.signed_by ?? null, m?.ended_by ?? null, m?.requested_by ?? null] as const;
  const found = [useActorIdentity(ids[0]), useActorIdentity(ids[1]), useActorIdentity(ids[2]), useActorIdentity(ids[3]), useActorIdentity(ids[4]), useActorIdentity(ids[5])];
  ids.forEach((id, i) => {
    const name = found[i]?.name;
    if (id && name) known.set(id, name);
  });
  return (actor: string) => known.get(actor) ?? actor.replace(/^(bot|human):/, '');
}

const signersOf = (m: MailMandate) => [...new Set(m.parts.map((p) => p.signed_by).filter((a): a is string => !!a))];

function stateWords(m: MailMandate, name: (a: string) => string): string {
  const by = m.ended_by && m.ended_by !== 'system' ? ` by ${name(m.ended_by)}` : '';
  const why = m.result?.why ? ` (${m.result.why})` : '';
  switch (m.state) {
    case 'active':
      return `Mandate given by ${signersOf(m).map(name).join(' and ')} until ${shortDay(m.expires_at)}.`;
    case 'declined':
      return `Declined${by}. Nothing changed.`;
    case 'voided':
      return `No longer valid${why}. Nothing changed; Agent Ops drafts it again.`;
    case 'expired':
      return 'The mandate ended on its end date, with its setup.';
    default:
      return `The mandate was revoked${by}${why}, with its setup.`;
  }
}

/** One line for a mandate that is gone and for one that is not the reader's, the same words, so it tells neither. */
const UNAVAILABLE = 'You can’t open this mandate, or it no longer exists.';

/** The card for one mandate, in the chat of a person it asks (a message's `refs.shows: ["mail_mandate:<id>"]`).
    One its reader cannot load says so in one line. */
export function MailMandateCard({ id }: { id: string }) {
  // Tico's answer to a typed yes brings the same card again: as it shows, every copy in the chat reads what now stands.
  const q = useQuery({ ...mailMandateQuery(id), retry: false, refetchOnMount: 'always' });
  const m = q.data;
  const name = useNames(m);
  const yes = useAction('settings.signMailMandate');
  const no = useAction('settings.declineMailMandate');
  const [said, setSaid] = useState<string | null>(null);
  const [revoking, setRevoking] = useState(false);
  if (q.error instanceof ApiError && (q.error.status === 404 || q.error.status === 403)) return <p className="ask-said">{UNAVAILABLE}</p>;
  if (!m) return q.isError ? <ReadFault what="This mandate" reads={[q]} inline /> : null;
  const target = `mail-mandate:${m.id}`;
  const bot = name(`bot:${m.bot}`);
  const agent = name(`bot:${m.agent}`);
  if (m.state !== 'draft') {
    return (
      <div data-target={target}>
        <p className="ask-said">
          {bot} on {m.mailbox}: {stateWords(m, name)} {m.may_revoke && <Verb onClick={() => setRevoking(true)}>Revoke</Verb>}
        </p>
        {m.state === 'active' && (
          <Facts label="Its limits">
            {m.limits.map((l) => (
              <div className="fact" key={l.setting}>
                <span>{settingWord(l.setting)}</span>
                <span className="fact-v">{limitWord(l)}</span>
              </div>
            ))}
          </Facts>
        )}
        {revoking && <RevokeMandate m={m} bot={bot} onClose={() => setRevoking(false)} />}
      </div>
    );
  }
  const answer = (r: { ok: boolean; why?: string; error?: string }) => setSaid(r.ok ? null : (r.why ?? r.error ?? 'Not done'));
  const steps: ConfirmStep[] = [
    ...m.limits.map((l): ConfirmStep => ({
      icon: l.setting === 'access' ? 'lock' : 'send',
      title: settingWord(l.setting),
      detail: l.setting === 'access' ? `${limitWord(l)}, on ${m.mailbox} only` : limitWord(l),
    })),
    { icon: 'alert', title: 'Anything else still asks you', detail: 'Another agent or mailbox, or any value past these limits' },
    { icon: 'check', title: 'Kept as they are: sends waiting to send, blocked recipients, Never rules above the agent.' },
    { icon: 'calendar', title: `Ends ${shortDay(m.expires_at)}, with every setup made under it, or when you revoke it.` },
  ];
  const left = m.parts.filter((p) => !p.signed_by).map((p) => `${PART[p.part] ?? p.part}, by ${p.who_can}`);
  // Who asked for it: a teammate may ask for one over someone else's mailbox.
  const asked = m.drafted_by === m.requested_by ? `Drafted by ${name(m.drafted_by)}.` : `Drafted by ${agent} at ${name(m.requested_by)}'s request.`;
  const half = signersOf(m).length > 0 ? ` Signed by ${signersOf(m).map(name).join(' and ')}. Still to sign: ${left.join('; ')}.` : '';
  return (
    <div data-target={target}>
      <ConfirmCard
        mark={<Dot state="wait" size={12} />}
        question={`Let ${agent} set up ${bot} on ${m.mailbox} for you?`}
        steps={steps}
        note={`${asked} ${agent} can then apply a setup inside these limits without asking you each time. You are told each time it does.${half}`}
        act="Give mandate"
        notNow="Decline"
        busy={yes.pending || no.pending}
        onAct={m.may_sign ? () => yes.run({ mandate: m.id, sha: m.content_sha256 }).then(answer) : undefined}
        onNotNow={m.may_decline ? () => no.run({ mandate: m.id }).then(answer) : undefined}
      />
      {said && (
        <p className="ask-said" role="alert">
          {said}
        </p>
      )}
    </div>
  );
}

/** The active mandates over a bot, or over a mailbox: limits, end, uses and Revoke. Nothing when there are none. */
export function MailMandates({ of, id }: { of: 'bots' | 'mailboxes'; id: string }) {
  const q = useQuery({ ...mailMandatesQuery(of, id), retry: false, enabled: !!id });
  const active = (q.data ?? []).filter((m) => m.state === 'active');
  if (!active.length) return null;
  return (
    <Facts label="Mandate">
      {active.map((m) => (
        <OneMandate key={m.id} m={m} onMailbox={of === 'mailboxes'} />
      ))}
    </Facts>
  );
}

function OneMandate({ m, onMailbox }: { m: MailMandate; onMailbox: boolean }) {
  const name = useNames(m);
  const [revoking, setRevoking] = useState(false);
  const bot = name(`bot:${m.bot}`);
  const last = m.uses[0];
  const used = last ? `Used ${m.uses_total === 1 ? 'once' : `${m.uses_total} times`}, last on ${shortDay(last.at)}.` : 'Not used yet.';
  const given = `${name(`bot:${m.agent}`)} may set up ${onMailbox ? bot : m.mailbox} until ${shortDay(m.expires_at)}, given by ${signersOf(m).map(name).join(' and ')}. ${used}`;
  return (
    <div className="fact setup-line" data-target={`mail-mandate:${m.id}`}>
      <span>{onMailbox ? `${bot}'s mandate` : 'Mail setup mandate'}</span>
      <span className="fact-v setup-v">
        <span className="setup-words">
          <span>{given}</span>
          <span>{m.limits.map((l) => `${settingWord(l.setting)}: ${limitWord(l)}`).join(' · ')}</span>
        </span>
        {m.may_revoke && <Verb onClick={() => setRevoking(true)}>Revoke</Verb>}
      </span>
      {revoking && <RevokeMandate m={m} bot={bot} onClose={() => setRevoking(false)} />}
    </div>
  );
}

function RevokeMandate({ m, bot, onClose }: { m: MailMandate; bot: string; onClose: () => void }) {
  const go = useAction('settings.revokeMailMandate');
  const [said, setSaid] = useState<string | null>(null);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Revoke the mandate for ${bot} on ${m.mailbox}?`}
      description="Agent Ops asks you for each setup again. A setup made under it ends too: what it set goes back, never looser than now."
      actions={
        <>
          <Button onClick={onClose} disabled={go.pending}>
            Cancel
          </Button>
          <Button variant="primary" busy={go.pending} onClick={() => void go.run({ mandate: m.id }).then((r) => (r.ok ? onClose() : setSaid(r.why ?? r.error ?? 'Not revoked')))}>
            Revoke
          </Button>
        </>
      }
    >
      {said && <p role="alert">{said}</p>}
    </Dialog>
  );
}
