import { useQuery } from '@tanstack/react-query';
import { Suspense, useEffect, useEffectEvent, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { reasonIn, useAction } from '@/actions';
import { Message, MessageBones, type ChatMessage } from '@/conversation';
import { meQuery } from '@/data';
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
import { Select } from '@/kit/Select';
import { lazyRetry } from '@/kit/lazyRetry';
import { ReadFault } from '@/pagekinds';
import { setupQuery, type KeyKind, type SetupRecord } from './queries';
import { ToolsPick } from './ToolsPick';
import { keepTranscript } from './transcript';
import './start.css';

/* The first run, in Tico's sheet (deck: walkthrough-v7, slides 12-15). Nothing runs before a plan is connected, so
   Tico's lines here are the app's own, with their cards in the chat: welcome, connect a plan (tested by its sign-in
   before anything runs), add an OpenRouter key, connect Gmail, name the tools the company uses (ToolsPick, names only), then live: the finish
   hands the rest to Tico, which sets the company up in its own chat (its set-up-the-company skill). Each step follows
   what is true: a connected plan or Google account is done whether it was done here or not. Skipping the plan and
   the OpenRouter key goes live at once, for a company that will run on a local model or connect one later. A skipped step is kept on
   this device, so a reload (a sign-in's return) skips it again; the tools answer, done or skipped, is kept on the setup
   record instead. A company given a brief (its goal, owners and plans, from the site) opens on connecting its AI and
   skips the tools: the brief named them. */

const ConnectPlan = lazyRetry(() => import('@/features/settings/exports').then((m) => ({ default: m.ConnectPlan })));
const ConnectGoogle = lazyRetry(() => import('@/features/library/exports').then((m) => ({ default: m.ConnectGoogle })));

const TICO = 'bot:tico';
const WELCOME = "Hi, I'm Tico. I help companies win, with a team of AI agents.";
const FAILED = 'That did not go through. Try again.';
const PLANQ = "Connect your own Claude, ChatGPT or Gemini subscription so your agents run on it. We recommend a subscription over an API key.";
const OPENROUTERQ = 'Add an OpenRouter key. It powers quick decisions and other AI models.';
const EMAILQ = 'Connect Gmail so agents can read and draft your mail.';
const TOOLSQ = 'What tools do you use?';
const GUIDES = 'https://github.com/ticoteam/tico/blob/main/docs';
const LATERQ = [
  'I start setting up your company once I have a model. Connect one of these anytime:',
  '- **A plan or key:** a Claude, ChatGPT or Gemini plan, or an Anthropic, OpenAI or OpenRouter API key, in [Settings › Providers](/settings/providers).',
  `- **A local model:** run it in an OpenClaw or Hermes agent on your computer, then pair that agent with Tico ([OpenClaw](${GUIDES}/openclaw-agents.md), [Hermes](${GUIDES}/hermes-agents.md)). Your Tico address is in [Settings › Computers](/settings/computers), under Add computer.`,
].join('\n');
const BRIEFQ = 'Your team is ready. Connect your AI so it can start.';
const TOUCHQ = ['I’ll reach you in the ', 'desktop app', ' when you’re needed. Change it anytime.'] as const;

const PLANS = [
  { kind: 'claude_token', runtime: 'claude', name: 'Claude' },
  { kind: 'codex_login', runtime: 'codex', name: 'ChatGPT' },
  // Google's plan signs in through Antigravity.
  { kind: 'antigravity_login', runtime: 'antigravity', name: 'Gemini' },
] as const satisfies readonly { kind: SignInKind; runtime: string; name: string }[];
/** How often a card waiting for a computer looks for one. */
const COMPUTER_POLL_MS = 3000;

/** The keys this server can hold (backend/model_subscriptions.py KINDS, and Tico's own OpenRouter key): Gemini has a plan
    and no key. */
const KEYS: readonly { value: KeyKind; label: string }[] = [
  { value: 'anthropic_key', label: 'Anthropic' },
  { value: 'openai_key', label: 'OpenAI' },
  { value: 'openrouter_key', label: 'OpenRouter' },
];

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
  const subs = useQuery(subscriptionsQuery);
  const providers = useQuery(providersQuery);
  const openRouter = !!providers.data?.openrouter_connected;
  const mine = useQuery(myGoogleQuery);
  const google = useQuery(googleQuery);
  const [skipped, skip] = useSkips('tico.setup.skipped.here');
  const [failed, setFailed] = useState(false);
  const finish = useAction('setup.finish');
  const touch = useTouchLine();

  const plan = (subs.data?.subscriptions ?? []).find(providerReady);
  const mailbox = mine.data?.status === 'connected' ? mine.data.mailbox || 'Connected' : google.data?.me?.covered_by_workspace ? google.data.me.mailbox : '';

  // Each step's line, with its card under it until it is done; the next step starts once it is done or skipped.
  const briefed = !!record.brief?.given;
  // Set up without a plan: the questions after it are for agents that can run, so Tico goes live at once.
  const connected = !!plan || openRouter;
  const planSkipped = !plan && skipped.has('plan');
  const later = planSkipped && !openRouter && skipped.has('openrouter');
  const planLine: Line = {
    id: 'plan',
    text: briefed ? BRIEFQ : PLANQ,
    card: plan ? <Done title={planName(plan)} sub={me.email || plan.name} /> : planSkipped ? <Done title="Model plan" skipped /> : openRouter ? <Done title="OpenRouter" sub="API key" /> : <PlanCard onSkip={() => skip('plan')} />,
  };
  const lines: Line[] = briefed ? [planLine] : [{ id: 'welcome', text: WELCOME }, planLine];
  // OpenRouter pasted as the plan itself is not asked for again.
  let next = connected;
  if ((plan || planSkipped) && !providers.isPending) {
    const skippedIt = skipped.has('openrouter');
    lines.push({
      id: 'openrouter',
      text: OPENROUTERQ,
      card: openRouter ? <Done title="OpenRouter" sub="API key" /> : skippedIt ? <Done title="OpenRouter" skipped /> : <OpenRouterCard onSkip={() => skip('openrouter')} />,
    });
    next = openRouter || (!!plan && skippedIt);
  } else if (plan) next = false;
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
    const names = (tools?.named ?? []).map((t) => t.name).join(', ');
    lines.push({
      id: 'tools',
      text: TOOLSQ,
      card:
        tools?.answered === 'done' ? (
          <Done title="Tools" sub={names || 'None named'} />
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

/** Whether a sign-in has nothing to run on: no computer is online, and this is not a Tico Cloud company, whose machine
    a Connect starts. Looks again until one is (nothing live says a computer came online). While either answer is
    unknown the sign-ins stay open, as a refused one says why. */
function useNoComputer(): boolean {
  const cloud = useQuery({ ...cloudMachinesQuery, retry: false });
  const selfHosted = cloud.isSuccess && !cloud.data.offered;
  const online = useQuery({
    ...computersQuery,
    select: (all) => all.some((c) => c.online),
    refetchInterval: ({ state }) =>
      selfHosted && state.status === 'success' && !state.data?.some((c) => c.online) ? COMPUTER_POLL_MS : false,
  });
  return selfHosted && online.isSuccess && !online.data;
}

/** Claude, ChatGPT or Gemini, signed in on a computer (ConnectPlan: retry, or paste its token, when that fails); another
    provider at any time; or an API key, which needs no computer. Done once the server says a plan is ready. */
function PlanCard({ onSkip }: { onSkip: () => void }) {
  const { data } = useQuery(subscriptionsQuery);
  const noComputer = useNoComputer();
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
            disabled={noComputer}
            onClick={() => {
              setPasting(false);
              setKind(plan.kind);
            }}
          >
            Connect
          </Button>
        </div>
      ))}
      {noComputer && !kind && (
        <span className="setup-hint" role="status">
          Starting your local computer… Subscription sign-in unlocks as soon as it connects, or paste an API key now. Installed without one?{' '}
          <Link href="/settings/computers">Add a computer</Link>
        </span>
      )}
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
        <>
          <div className="setup-acts">
            <Button
              variant="quiet"
              onClick={() => {
                setKind(null);
                setPasting(true);
              }}
            >
              API key
            </Button>
            <Button onClick={onSkip}>Skip</Button>
          </div>
          <span className="setup-hint">Using a local model? Skip this; connect one anytime later.</span>
        </>
      )}
    </div>
  );
}

function KeyForm({ onCancel }: { onCancel: () => void }) {
  const [kind, setKind] = useState<KeyKind>('anthropic_key');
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
    if (r.ok) setSecret('');
    else setError(reasonIn(r) ?? FAILED);
  };
  return (
    <form className="setup-key" onSubmit={(e) => void submit(e)}>
      <Select label="Provider" labelHidden options={KEYS} value={kind} onValueChange={setKind} />
      <Field label="Key" labelHidden placeholder="API key" type="password" value={secret} onValueChange={setSecret} autoComplete="off" />
      {mayShare && <Checkbox label="Company key (shared with team and Decide)" checked={company} onCheckedChange={setCompany} disabled={paste.pending} />}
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

/** The company's OpenRouter key, for Decide and for models no subscription covers, or Skip. */
function OpenRouterCard({ onSkip }: { onSkip: () => void }) {
  const [secret, setSecret] = useState('');
  const [error, setError] = useState<string | null>(null);
  const paste = useAction('setup.pasteKey');
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!secret.trim()) return;
    setError(null);
    const r = await paste.run({ kind: 'openrouter_key', secret });
    if (r.ok) setSecret('');
    else setError(reasonIn(r) ?? FAILED);
  };
  return (
    <form className="setup-card kcard" onSubmit={(e) => void submit(e)}>
      <Field label="OpenRouter key" labelHidden placeholder="OpenRouter key" type="password" value={secret} onValueChange={setSecret} autoComplete="off" />
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="setup-acts">
        <a className="verb" href="https://openrouter.ai/keys" target="_blank" rel="noopener noreferrer">
          Get a key
        </a>
        <Button onClick={onSkip} disabled={paste.pending}>
          Skip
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
