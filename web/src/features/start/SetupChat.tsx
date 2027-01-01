import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Suspense, useEffect, useEffectEvent, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { reasonIn, useAction } from '@/actions';
import { Message, MessageBones, type ChatMessage } from '@/conversation';
import { configQuery, meQuery, selfHosted } from '@/data';
import { desktop } from '@/desktop';
import { googleQuery, myGoogleQuery } from '@/features/library/routing';
import { desktopDownloadQuery, downloadHref, systemOf } from '@/features/notices/exports';
import { cloudMachinesQuery, providerReady, providersQuery, subscriptionsQuery, type SignInKind } from '@/features/settings/routing';
import { computersQuery } from '@/features/team/routing';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { lazyRetry } from '@/kit/lazyRetry';
import { ReadFault } from '@/pagekinds';
import { setupQuery, type KeyKind, type SetupRecord } from './queries';
import { PlanImport } from './PlanImport';
import { ToolsPick } from './ToolsPick';
import { keepTranscript } from './transcript';
import './start.css';

/* The first run, in Tico's sheet (deck: walkthrough-v7, slides 12-15). Nothing runs before a plan is connected, so
   Tico's lines here are the app's own, with their cards in the chat: welcome, connect your AI (one card with every way:
   a subscription, tested by its sign-in, or a key; as many as they like, then Continue), connect Gmail, name the tools the company uses (ToolsPick, names only), then live: the finish
   hands the rest to Tico, which sets the company up in its own chat (its set-up-the-company skill). Each step follows
   what is true: a connected plan or Google account shows as connected whether it was done here or not. Skipping the AI
   step goes live at once, for a company that will run on a local model or connect one later. A step passed (Skip, or
   Continue) is kept on this device, so a reload (a sign-in's return) passes it again; the tools answer, done or skipped, is kept on the setup
   record instead. A company given a brief (its goal, owners and plans, from the site) opens on connecting its AI and
   skips the tools: the brief named them. */

const ConnectPlan = lazyRetry(() => import('@/features/settings/exports').then((m) => ({ default: m.ConnectPlan })));
const ConnectGoogle = lazyRetry(() => import('@/features/library/exports').then((m) => ({ default: m.ConnectGoogle })));

const TICO = 'bot:tico';
const WELCOME = "Hi, I'm Tico. Give me a goal and I’ll help split the work among your agents. You can see who owns each task and what needs your approval.";
const FAILED = 'That did not go through. Try again.';
const PLANQ = 'Connect your AI. Choose one subscription or API key to start. You can add more later.';
const EMAILQ = 'Connect Gmail so agents can read and draft your mail.';
const TOOLSQ = 'What tools do you use?';
const GUIDES = 'https://github.com/ticoteam/tico/blob/main/docs';
const LATERQ = [
  'I start setting up your company once I have a model. Connect one of these anytime:',
  '- **A plan or key:** a Claude, ChatGPT or Gemini plan, or an Anthropic, OpenAI or OpenRouter API key, in [Settings › Providers](/settings/providers).',
  `- **A local model:** run it in an OpenClaw or Hermes agent on your computer, then pair that agent with Tico ([OpenClaw](${GUIDES}/openclaw-agents.md), [Hermes](${GUIDES}/hermes-agents.md)). Your Tico address is in [Settings › Computers](/settings/computers), under Add computer.`,
].join('\n');
const BRIEFQ = 'Your team is ready. Connect your AI.';
const TOUCHQ = ['I’ll reach you in the ', 'desktop app', ' when you’re needed. Change it anytime.'] as const;

const PLANS = [
  { kind: 'claude_token', name: 'Claude' },
  { kind: 'codex_login', name: 'ChatGPT' },
  // Google's plan signs in through Antigravity.
  { kind: 'antigravity_login', name: 'Gemini' },
] as const satisfies readonly { kind: SignInKind; name: string }[];
/** How often a card waiting for a computer looks for one. */
const COMPUTER_POLL_MS = 3000;

/** The keys this server can hold (backend/model_subscriptions.py KINDS, and Tico's own OpenRouter key): Gemini has a plan
    and no key. */
const KEYS: readonly { kind: KeyKind; name: string; from: string }[] = [
  { kind: 'openrouter_key', name: 'OpenRouter key', from: 'https://openrouter.ai/keys' },
  { kind: 'openai_key', name: 'OpenAI key', from: 'https://platform.openai.com/api-keys' },
  { kind: 'anthropic_key', name: 'Anthropic key', from: 'https://platform.claude.com/settings/keys' },
];

interface Line {
  id: string;
  text: string;
  card?: ReactNode;
}
type Me = { id: string; email?: string; role?: string };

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
  return <Chat me={me} record={record.data} />;
}

/** The steps skipped on this device, read again after a reload. */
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
  const system = desktop() || phone ? null : systemOf(navigator);
  const download = useQuery({ ...desktopDownloadQuery(system ?? 'mac'), enabled: !!system });
  const [before, app, after] = TOUCHQ;
  return system ? `${before}[${app}](${downloadHref(download.data)})${after}` : `${before}${app}${after}`;
}

function Chat({ me, record }: { me: Me; record: SetupRecord }) {
  const config = useQuery(configQuery);
  const subs = useQuery(subscriptionsQuery);
  const providers = useQuery(providersQuery);
  const openRouter = !!providers.data?.openrouter_connected;
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const [skipped, skip] = useSkips('tico.setup.skipped.here');
  const [failed, setFailed] = useState(false);
  const finish = useAction('setup.finish');
  const touch = useTouchLine();

  const ready = (subs.data?.subscriptions ?? []).filter(providerReady);
  const mailbox = mine.data?.status === 'connected' ? mine.data.mailbox || 'Connected' : google.data?.me?.covered_by_workspace ? google.data.me.mailbox : '';

  // Each step's line, with its card under it until it is done; the next step starts once it is done or skipped.
  const briefed = !!record.brief?.given;
  const names = [...new Set([...ready.map(aiName), ...(openRouter ? ['OpenRouter'] : [])])];
  const passed = skipped.has('plan');
  // Set up without any AI: the questions after it are for agents that can run, so Tico goes live at once.
  const known = !subs.isPending && !providers.isPending;
  const later = passed && known && !names.length;
  const canImport = me.role === 'owner' && selfHosted(config.data) && record.needed && !record.completed && !briefed;
  const planLine: Line = {
    id: 'plan',
    text: briefed ? BRIEFQ : PLANQ,
    card: !passed ? (
      <AiCard canImport={canImport} ready={ready.map((s) => rowOf(s.kind))} openRouter={openRouter} any={names.length > 0} onNext={() => skip('plan')} />
    ) : known ? (
      <Done title={names.join(', ') || 'Your AI'} sub={openRouter ? 'Saved' : 'Connected'} skipped={!names.length} />
    ) : null,
  };
  const lines: Line[] = briefed ? [planLine] : [{ id: 'welcome', text: WELCOME }, planLine];
  let next = passed && names.length > 0;
  if (next) {
    const skippedIt = skipped.has('email');
    lines.push({
      id: 'email',
      text: EMAILQ,
      card: mailbox ? <Done title="Email" sub={mailbox} /> : skippedIt ? <Done title="Email" skipped /> : <EmailCard onSkip={() => skip('email')} />,
    });
    next = !!mailbox || skippedIt;
  }
  if (next && !briefed) {
    const tools = record.tools;
    const picked = (tools?.named ?? []).map((t) => t.name).join(', ');
    lines.push({
      id: 'tools',
      text: TOOLSQ,
      card:
        tools?.answered === 'done' ? (
          <Done title="Tools" sub={picked || 'None named'} />
        ) : tools?.answered === 'skipped' ? (
          <Done title="Tools" skipped />
        ) : (
          <ToolsPick failed={FAILED} />
        ),
    });
    next = tools?.answered === 'done' || tools?.answered === 'skipped';
  }
  if (later) {
    lines.push({ id: 'later', text: LATERQ });
    next = true;
  }
  if (next) lines.push({ id: 'touch', text: touch });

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

/** The card's row for a connected plan or key: a Claude plan signed in on a computer is the same row as one by token. */
const rowOf = (kind: string) => (kind === 'claude_login' ? 'claude_token' : kind);
const aiName = (s: { kind: string; name: string }) => [...PLANS, ...KEYS].find((p) => p.kind === rowOf(s.kind))?.name ?? s.name;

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

/** A new Cloud company can be waiting for its first list of machines. Once offered, Connect can start one.
    A local computer coming online also enables sign-in. Unknown status leaves Connect open to explain a refusal. */
function useComputerWait(): 'hosted' | 'local' | null {
  const client = useQueryClient();
  const cloud = useQuery({
    ...cloudMachinesQuery,
    retry: false,
    refetchInterval: ({ state }) => {
      if (state.status !== 'success' || state.data?.hybrid?.mode !== 'hosted' || state.data.offered) return false;
      return client.getQueryData(computersQuery.queryKey)?.some((c) => c.online) ? false : COMPUTER_POLL_MS;
    },
  });
  const needsComputer = cloud.isSuccess && !cloud.data.offered;
  const online = useQuery({
    ...computersQuery,
    select: (all) => all.some((c) => c.online),
    refetchInterval: ({ state }) =>
      needsComputer && state.status === 'success' && !state.data?.some((c) => c.online) ? COMPUTER_POLL_MS : false,
  });
  if (!needsComputer || !online.isSuccess || online.data) return null;
  return cloud.data.hybrid?.mode === 'hosted' ? 'hosted' : 'local';
}

/** Every way to connect an AI, a row each: a subscription signed in on a computer (ConnectPlan: retry, or paste its token,
    when that fails), or an API key, which needs no computer. A row is done once the server says it is ready, and the
    card stays until Continue, so more than one can be connected. */
function AiCard({ canImport, ready, openRouter, any, onNext }: { canImport: boolean; ready: readonly string[]; openRouter: boolean; any: boolean; onNext: () => void }) {
  const { data } = useQuery(subscriptionsQuery);
  const waiting = useComputerWait();
  const [open, setOpen] = useState<SignInKind | KeyKind | null>(null);
  const has = (kind: string) => (kind === 'openrouter_key' ? openRouter : ready.includes(kind));
  // A plan that is there but not ready says why, so the person knows to reconnect or switch.
  const broken = (data?.subscriptions ?? []).find((s) => !providerReady(s));
  const row = (kind: SignInKind | KeyKind, name: string, disabled = false) => (
    <div className="setup-row">
      <b>{name}</b>
      {has(kind) ? (
        <span className="setup-mark" role="img" aria-label={`${name} ${kind === 'openrouter_key' ? 'saved' : 'connected'}`}>
          <Icon name="check" />
        </span>
      ) : open === kind && KEYS.some((key) => key.kind === kind) ? null : (
        <Button variant={open === kind ? 'quiet' : undefined} disabled={disabled} aria-label={`Connect ${name}`} aria-expanded={open === kind} onClick={() => setOpen(kind)}>
          Connect
        </Button>
      )}
    </div>
  );
  return (
    <div className="setup-card kcard">
      {PLANS.map((plan) => (
        <div className="setup-way" key={plan.kind}>
          {row(plan.kind, `${plan.name} subscription`, waiting !== null)}
          {open === plan.kind && !has(plan.kind) && (
            <Suspense fallback={null}>
              <ConnectPlan kind={plan.kind} inline onClose={() => setOpen(null)} />
            </Suspense>
          )}
        </div>
      ))}
      {KEYS.map((key) => (
        <div className="setup-way" key={key.kind}>
          {row(key.kind, key.name)}
          {key.kind === 'openrouter_key' && (open === key.kind || openRouter) && (
            <span className="setup-hint">The Assistant gets this key. OpenRouter checks it on use. To share it with another agent after setup, open Library › Apps › OpenRouter.</span>
          )}
          {open === key.kind && !has(key.kind) && <KeyForm {...key} onCancel={() => setOpen(null)} />}
        </div>
      ))}
      {waiting === 'hosted' && !open && (
        <span className="setup-hint" role="status">
          Waiting for Tico Cloud. You can connect a subscription when it’s ready or paste an API key now.
        </span>
      )}
      {waiting === 'local' && !open && (
        <span className="setup-hint" role="status">
          Starting your local computer… Subscription sign-in unlocks as soon as it connects, or paste an API key now. Installed without one?{' '}
          <Link href="/settings/computers">Add a computer</Link>
        </span>
      )}
      {broken && !open && (
        <span className="f-err" role="status">
          {`${broken.name}: ${broken.problem || 'reconnect it'}`}
        </span>
      )}
      <div className="setup-acts">
        <PlanImport allowed={canImport && (!open || has(open))} />
        <Button variant={any ? 'primary' : undefined} onClick={onNext}>
          {any ? 'Continue' : 'Skip'}
        </Button>
      </div>
    </div>
  );
}

function KeyForm({ kind, name, from, onCancel }: { kind: KeyKind; name: string; from: string; onCancel: () => void }) {
  const [secret, setSecret] = useState('');
  // On from the start: the owner's first key is what turns Decide on.
  const [company, setCompany] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const paste = useAction('setup.pasteKey');
  // An OpenRouter key is Tico's own, so there is nobody to choose for it.
  const mayShare = kind !== 'openrouter_key';
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!secret.trim()) return;
    setError(null);
    const r = await paste.run({ kind, secret, ...(mayShare && company && { company: true }) });
    // The key lives in this field only, and leaves it once it is taken.
    if (r.ok) {
      setSecret('');
      onCancel();
    } else setError(reasonIn(r) ?? FAILED);
  };
  return (
    <form className="setup-key" onSubmit={(e) => void submit(e)}>
      <Field label={name} labelHidden placeholder={name} type="password" value={secret} onValueChange={setSecret} autoComplete="off" autoFocus />
      {mayShare && <Checkbox label="Company key (shared with team and Decide)" checked={company} onCheckedChange={setCompany} disabled={paste.pending} />}
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="setup-acts">
        <a className="verb" href={from} target="_blank" rel="noopener noreferrer">
          Get a key
        </a>
        <Button variant="quiet" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" busy={paste.pending} disabled={!secret.trim()}>
          Save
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

/** The person's own Gmail (Tools › Settings › Email's Connect Google), or Skip: never a dead end. */
function EmailCard({ onSkip }: { onSkip: () => void }) {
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
      <Suspense
        fallback={
          <div className="setup-acts">
            <Button onClick={onSkip}>Skip</Button>
          </div>
        }
      >
        <ConnectGoogle onSkip={onSkip} />
      </Suspense>
    </div>
  );
}
