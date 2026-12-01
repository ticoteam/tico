import { useQuery } from '@tanstack/react-query';
import { Suspense, lazy, useEffect, useEffectEvent, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { reasonIn, useAction } from '@/actions';
import { Message, MessageBones, type ChatMessage } from '@/conversation';
import { configQuery, meQuery } from '@/data';
import { desktopApp } from '@/desktop';
import { googleQuery, myGoogleQuery, toolsQuery, type ToolRow } from '@/features/library/routing';
import { desktopDownloadQuery, downloadHref, systemOf } from '@/features/notices/exports';
import { providerReady, subscriptionsQuery, type SignInKind } from '@/features/settings/routing';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Select } from '@/kit/Select';
import { ReadFault } from '@/pagekinds';
import { setupQuery, type FilePerson, type KeyKind, type SetupRecord } from './queries';
import { keepTranscript } from './transcript';
import './start.css';

/* The first run, in Tico's sheet (deck: walkthrough-v7, slides 12-15). Nothing runs before a plan is connected, so
   Tico's lines here are the app's own, with their cards in the chat: welcome, connect a plan (tested by its sign-in
   before anything runs), connect Gmail, connect the tools a setup file named, invite the people it named, then live.
   A company a setup file made lands on Tasks with its approved drafts starting; one started here hands the rest to
   Tico, which sets it up in its own chat (its set-up-the-company skill). Each step follows what is true: a connected
   plan, Google account or tool, or a sent invite, is done whether it was done here or not. A skipped step is kept on
   this device, so a reload (a sign-in's return) skips it again. */

const ConnectPlan = lazy(() => import('@/features/settings/exports').then((m) => ({ default: m.ConnectPlan })));
const ConnectGoogle = lazy(() => import('@/features/library/exports').then((m) => ({ default: m.ConnectGoogle })));
const ConnectTool = lazy(() => import('@/features/library/exports').then((m) => ({ default: m.ConnectTool })));

const TICO = 'bot:tico';
const FAILED = 'That did not go through. Try again.';
const PLANQ = 'Agents run on your AI plan. Connect Claude or ChatGPT.';
const EMAILQ = 'Connect Gmail so agents can read and draft your mail.';
const TOUCHQ = ['I’ll reach you in the ', 'desktop app', ' when you’re needed. Change it anytime.'] as const;
const LASTLINE = 'Your org chart, goals and what needs you are on the left. I’m here when you need me.';
const PLASTLINE = 'Tap your company’s icon for the org chart, goals and what needs you. I’m here when you need me.';

const PLANS = [
  { kind: 'claude_token', runtime: 'claude', name: 'Claude' },
  { kind: 'codex_login', runtime: 'codex', name: 'ChatGPT' },
] as const;

const KEYS: readonly { value: KeyKind; label: string }[] = [
  { value: 'anthropic_key', label: 'Anthropic' },
  { value: 'openai_key', label: 'OpenAI' },
];

/** What a tool a setup file names is for, as the site says it: the card's tile and line. */
const TOOL_INFO: Record<string, readonly [string, string]> = {
  shopify: ['Sh', 'Your store'],
  slack: ['S', 'Where your team talks'],
  linear: ['L', 'Where you track work'],
  hubspot: ['H', 'Where you keep customers'],
};
/** Named tools the email step connects. */
const MAIL = new Set(['gmail', 'google']);

interface Line {
  id: string;
  text: string;
  card?: ReactNode;
}
type Me = { id: string; email?: string };

export function SetupChat() {
  const record = useQuery(setupQuery);
  const me = useQuery(meQuery).data;
  if (record.isError)
    return (
      <div className="chat-body">
        <ReadFault what="Setup" reads={[record]} />
      </div>
    );
  if (!record.data || !me?.id) return <MessageBones label="Loading setup" />;
  return <Chat record={record.data} me={me} />;
}

const listOf = (words: readonly string[]) => (words.length < 2 ? (words[0] ?? '') : `${words.slice(0, -1).join(', ')} and ${words.at(-1)}`);
const drafts = (n: number) => `${n} approved ${n === 1 ? 'draft is' : 'drafts are'}`;

/** "Priya", "Priya and Leo", "Priya, Leo and Sam": first names. */
export function namesOf(people: readonly FilePerson[]): string {
  return listOf(people.map((p) => p.name.trim().split(/\s+/)[0] || p.name));
}

/** What Tico says first: a company a setup file made is welcomed back with its drafts; any other meets Tico. */
export function welcomeOf(record: SetupRecord, company: string): string {
  if (!record.company_import) return "Hi, I'm Tico. I help companies win, with a team of AI agents.";
  const { approved = 0, waiting = 0 } = record.company_import.drafts ?? {};
  const saved = `Welcome back. ${company || 'Your company'} is saved.`;
  if (approved > 0) return `${saved} ${drafts(approved)} waiting for your plan.`;
  return waiting > 0 ? `${saved} ${waiting} ${waiting === 1 ? 'draft is' : 'drafts are'} waiting for your yes.` : saved;
}

/** Live, with the approved drafts that start now. */
export const liveOf = (approved: number) => (approved > 0 ? `You’re live. Your ${drafts(approved)} starting.` : 'You’re live.');

/** The connection a named tool has, once it works or waits to be checked (not one that needs a key or a sign-in). */
function connectionOf(rows: readonly ToolRow[] | undefined, id: string): ToolRow | undefined {
  // an agent's declaration is not a connection, and a sign-in still owed is not one yet; a key or a website waiting
  // to be checked is, and any other row (Slack, GitHub: always listed, Off as idle) only when on
  const ours = (r: ToolRow) => (id === 'slack' ? r.kind === 'slack' : r.kind !== 'declared' && (r.service === id || r.vendor === id));
  const works = (r: ToolRow) => (r.kind === 'api' || r.kind === 'website' ? r.status.tone !== 'fail' && r.status.tone !== 'wait' : r.status.tone === 'ok');
  return rows?.find((r) => ours(r) && works(r) && !r.requestable);
}

/** The steps skipped on this device for this setup (a file's fingerprint), read again after a reload. */
function useSkips(key: string) {
  const [skipped, setSkipped] = useState<readonly string[]>(() => {
    try {
      const kept: unknown = JSON.parse(localStorage.getItem(key) ?? '[]');
      return Array.isArray(kept) ? kept.filter((s): s is string => typeof s === 'string') : [];
    } catch {
      return [];
    }
  });
  const skip = (step: string) => {
    const next = [...skipped, step];
    setSkipped(next);
    try {
      localStorage.setItem(key, JSON.stringify(next));
    } catch {
      // kept for this page only
    }
  };
  return [new Set(skipped), skip] as const;
}

/** "the desktop app", linked to its download in a computer's browser. */
function useTouchLine(): string {
  const phone = document.documentElement.dataset.layout === 'cards';
  const system = desktopApp() || phone ? null : systemOf(navigator);
  const download = useQuery({ ...desktopDownloadQuery(system ?? 'mac'), enabled: !!system });
  const [before, app, after] = TOUCHQ;
  return system ? `${before}[${app}](${downloadHref(download.data)})${after}` : `${before}${app}${after}`;
}

function Chat({ record, me }: { record: SetupRecord; me: Me }) {
  const { data: config } = useQuery(configQuery);
  const subs = useQuery(subscriptionsQuery);
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const file = record.company_import;
  const tools = (file?.tools ?? []).filter((t) => !MAIL.has(t.id));
  const index = useQuery({ ...toolsQuery, enabled: tools.length > 0 });
  const [skipped, skip] = useSkips(`tico.setup.skipped.${file?.fingerprint || 'here'}`);
  const [failed, setFailed] = useState(false);
  const finish = useAction('setup.finish');
  const touch = useTouchLine();

  const plan = (subs.data?.subscriptions ?? []).find(providerReady);
  const company = config?.company_name || record.names.company_name;
  const mailbox = mine.data?.status === 'connected' ? mine.data.mailbox || 'Connected' : google.data?.me?.covered_by_workspace ? google.data.me.mailbox : '';
  const people = (file?.people ?? []).filter((p) => !!p.email?.trim());

  // Each step's line, with its card under it until it is done; the next step starts once it is done or skipped.
  const lines: Line[] = [
    { id: 'welcome', text: welcomeOf(record, company) },
    { id: 'plan', text: PLANQ, card: plan ? <Done title={planName(plan)} sub={me.email || plan.name} /> : <PlanCard /> },
  ];
  let next = !!plan;
  if (next) {
    const skippedIt = skipped.has('email');
    lines.push({
      id: 'email',
      text: EMAILQ,
      card: mailbox ? <Done title="Email" sub={mailbox} /> : skippedIt ? <Done title="Email" skipped /> : <EmailCard onSkip={() => skip('email')} />,
    });
    next = !!mailbox || skippedIt;
  }
  if (next && tools.length) {
    const cards: ReactNode[] = [];
    for (const t of tools) {
      const step = `tool:${t.id}`;
      if (connectionOf(index.data?.rows, t.id)) cards.push(<Done key={t.id} title={t.name} sub="Connected" />);
      else if (skipped.has(step)) cards.push(<Done key={t.id} title={t.name} skipped />);
      else {
        cards.push(<ToolCard key={t.id} id={t.id} name={t.name} onSkip={() => skip(step)} />);
        next = false;
        break;
      }
    }
    lines.push({ id: 'tools', text: `Next, your tools: ${listOf(tools.map((t) => t.name))}.`, card: cards });
  }
  if (next && people.length) {
    const invited = people.filter((p) => p.invited_at);
    const settled = invited.length === people.length || skipped.has('invite');
    lines.push({
      id: 'invite',
      text: `Invite ${namesOf(people)}?`,
      card: settled ? <Done title="Invite people" sub={invited.length ? `${namesOf(invited)} invited` : undefined} skipped={!invited.length} /> : <InviteCard people={people} onSkip={() => skip('invite')} />,
    });
    next = settled;
  }
  if (next) {
    lines.push({ id: 'touch', text: touch });
    if (file) {
      const phone = document.documentElement.dataset.layout === 'cards';
      lines.push({ id: 'live', text: liveOf(file.drafts?.approved ?? 0) }, { id: 'last', text: phone ? PLASTLINE : LASTLINE });
    }
  }

  const goLive = async () => {
    // What was said here stays above Tico's chat once the sheet shows it (the finish swaps this chat for it).
    keepTranscript(asMessages(lines));
    const r = await finish.run({});
    if (!r.ok) {
      keepTranscript([]);
      setFailed(true);
    }
  };
  // Every step done or skipped: live, once.
  const begin = useEffectEvent(() => void goLive());
  const started = useRef(false);
  useEffect(() => {
    if (!next || started.current) return;
    started.current = true;
    begin();
  }, [next]);

  return (
    <div className="chat-body setup-chat" role="log" aria-label="Setup with Tico">
      {lines.map((l, i) => (
        <Message key={l.id} m={{ id: `tmp:setup:${l.id}`, sender_id: TICO, body: l.text }} variant="tico" me={me.id} cont={i > 0} below={() => l.card ?? null} />
      ))}
      {finish.pending && (
        <p className="setup-wait" role="status">
          Going live
        </p>
      )}
      {failed && (
        <div className="setup-card kcard" role="alert">
          <span>{FAILED}</span>
          <div className="setup-acts">
            <Button
              variant="primary"
              onClick={() => {
                setFailed(false);
                return goLive();
              }}
            >
              Try again
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

const planName = (s: { runtime?: string | null; name: string }) => PLANS.find((p) => p.runtime === s.runtime)?.name ?? s.name;

/** The chat's lines as messages, a second apart and ending now, so they sort before whatever Tico says next. */
function asMessages(lines: Line[]): ChatMessage[] {
  const end = Date.now();
  return lines.map((l, i) => ({
    id: `tmp:setup:${l.id}`,
    sender_id: TICO,
    body: l.text,
    created_at: new Date(end - (lines.length - i) * 1000).toISOString(),
  }));
}

/* ---------------------------------------------------------------- the cards */

/** Claude or ChatGPT, signed in on a computer (ConnectPlan: retry, or paste its token, when that fails); another
    provider at any time; or an API key. Done once the server says a plan is ready. */
function PlanCard() {
  const { data } = useQuery(subscriptionsQuery);
  const [kind, setKind] = useState<SignInKind | null>(null);
  const [pasting, setPasting] = useState(false);
  // A plan that is there but not ready says why, so the person knows to reconnect or switch.
  const broken = (data?.subscriptions ?? []).find((s) => !providerReady(s));
  return (
    <div className="setup-card kcard">
      {PLANS.map((plan) => (
        <div className="setup-row" key={plan.kind}>
          <b>{plan.name}</b>
          <Button
            variant={kind === plan.kind ? 'quiet' : undefined}
            onClick={() => {
              setPasting(false);
              setKind(plan.kind);
            }}
          >
            Connect
          </Button>
        </div>
      ))}
      {broken && !kind && (
        <span className="f-err" role="status">
          {`${broken.name}: ${broken.problem || 'reconnect it'}`}
        </span>
      )}
      {kind && (
        <Suspense fallback={null}>
          <ConnectPlan key={kind} kind={kind} inline onClose={() => setKind(null)} />
        </Suspense>
      )}
      {pasting ? (
        <KeyForm onCancel={() => setPasting(false)} />
      ) : (
        <Button
          variant="quiet"
          onClick={() => {
            setKind(null);
            setPasting(true);
          }}
        >
          API key
        </Button>
      )}
    </div>
  );
}

function KeyForm({ onCancel }: { onCancel: () => void }) {
  const [kind, setKind] = useState<KeyKind>('anthropic_key');
  const [secret, setSecret] = useState('');
  const [error, setError] = useState<string | null>(null);
  const paste = useAction('setup.pasteKey');
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!secret.trim()) return;
    setError(null);
    const r = await paste.run({ kind, secret });
    // The key lives in this field only, and leaves it once it is taken.
    if (r.ok) setSecret('');
    else setError(reasonIn(r) ?? FAILED);
  };
  return (
    <form className="setup-key" onSubmit={(e) => void submit(e)}>
      <Select label="Provider" labelHidden options={KEYS} value={kind} onValueChange={setKind} />
      <Field label="Key" labelHidden placeholder="API key" type="password" value={secret} onValueChange={setSecret} autoComplete="off" />
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="setup-acts">
        <Button variant="quiet" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" busy={paste.pending} disabled={!secret.trim()}>
          Connect
        </Button>
      </div>
    </form>
  );
}

/** A step's card once it is done, or skipped. */
function Done({ title, sub, skipped = false }: { title: string; sub?: string; skipped?: boolean }) {
  return (
    <div className="setup-card kcard">
      <div className="setup-row">
        <span className={skipped ? 'setup-mark is-skipped' : 'setup-mark'}>
          <Icon name={skipped ? 'arrow' : 'check'} />
        </span>
        <span className="setup-what">
          <b>{title}</b>
          <span className="setup-sub">{skipped ? 'Skipped' : sub}</span>
        </span>
      </div>
    </div>
  );
}

const SkipButton = ({ onSkip }: { onSkip: () => void }) => <Button onClick={onSkip}>Skip</Button>;

/** The person's own Gmail (Tools › Settings › Email's Connect Google), or Skip: never a dead end. */
function EmailCard({ onSkip }: { onSkip: () => void }) {
  const skip = <SkipButton onSkip={onSkip} />;
  return (
    <div className="setup-card kcard">
      <div className="setup-row">
        <span className="setup-tile">
          <Icon name="mail" />
        </span>
        <span className="setup-what">
          <b>Email</b>
          <span className="setup-sub">Your inbox</span>
        </span>
      </div>
      <Suspense fallback={<div className="setup-acts">{skip}</div>}>
        <ConnectGoogle skip={skip} />
      </Suspense>
    </div>
  );
}

function ToolCard({ id, name, onSkip }: { id: string; name: string; onSkip: () => void }) {
  const [tile, sub] = Object.hasOwn(TOOL_INFO, id) ? TOOL_INFO[id]! : [name.slice(0, 1).toUpperCase(), ''];
  const skip = <SkipButton onSkip={onSkip} />;
  return (
    <div className="setup-card kcard">
      <div className="setup-row">
        <span className="setup-tile">{tile}</span>
        <span className="setup-what">
          <b>{name}</b>
          {sub && <span className="setup-sub">{sub}</span>}
        </span>
      </div>
      <Suspense fallback={<div className="setup-acts">{skip}</div>}>
        <ConnectTool id={id} name={name} skip={skip} />
      </Suspense>
    </div>
  );
}

/** Each person the file named with an email, invited one at a time, or Just me. */
function InviteCard({ people, onSkip }: { people: FilePerson[]; onSkip: () => void }) {
  const invite = useAction('setup.invite');
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false); // one invite at a time, and Just me waits for it
  const send = async (person: FilePerson) => {
    setError(null);
    setSending(true);
    const r = await invite.run({ person: person.id });
    setSending(false);
    if (!r.ok) setError(reasonIn(r) ?? FAILED);
  };
  return (
    <div className="setup-card kcard">
      {people.map((p) => (
        <div className="setup-row" key={p.id}>
          <Avatar kind="person" name={p.name} size={28} decorative />
          <span className="setup-what">
            <b>{p.name}</b>
            <span className="setup-sub">{p.email}</span>
          </span>
          {p.invited_at ? <span className="setup-sub">Invited</span> : <Button disabled={sending} onClick={() => send(p)}>Invite</Button>}
        </div>
      ))}
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="qchips setup-chips">
        <button type="button" className="qchip" disabled={sending} onClick={onSkip}>
          {people.some((p) => p.invited_at) ? 'Done' : 'Just me'}
        </button>
      </div>
    </div>
  );
}
