import { useQuery } from '@tanstack/react-query';
import { Suspense, useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactElement, type ReactNode } from 'react';
import { useAction } from '@/actions';
import { meQuery, useActorIdentity, useIdentities } from '@/data';
import { copyText } from '@/lib/clipboard';
import { Avatar, type AvatarKind, type AvatarSize } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { ConfirmCard, type ConfirmStep } from '@/kit/ConfirmCard';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { SkeletonRows } from '@/kit/Skeleton';
import { lazyRetry } from '@/kit/lazyRetry';
import { toast } from '@/kit/Toast';
import { DidLine } from '@/kit/DidLine';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { agentWords, isTico, TICO_NAME } from '@/lib/actors';
import { fmtWhen } from '@/lib/format';
import { newAddressFor } from '@/oldAddress/map';
import { Dot } from '@/tico/dot';
import { dotFor } from './TicoDot';
import { clock, took } from './dates';
import { Markdown } from '@/kit/Markdown';
import { PictureViewer, type Picture } from '@/kit/PictureViewer';
import { Viewer } from '@/kit/Viewer';
import { faultHides, ReadFault } from '@/pagekinds';
import { Quote } from './Quote';
import { namedMentions } from './mentions';
import { isPicture, linkRender, ownFile, richText, Shelf } from './Rich';
import { unwarned, useRuleBreaks } from './RuleBreaks';
import { fromSlack, proposalQuery, retryWake, runActivityQuery, stopRun, THINKING, type ShownOnce, takeShownOnce, type Proposal as Card, undoApproval, slackPlaceOf, slackThreadQuery, type SlackPlace, withdrawMentions } from './queries';
import type { WakeRetry } from './replying';
import type { BotFix, ChatMessage, LeftRunning, LiveRun, ReplyQuote, Variant } from './types';
import { api, ApiError, type ApiPath } from '@/api/client';

export interface Who {
  name: string;
  kind: AvatarKind | 'tico';
  hue: number;
}

/** A teammate's avatar, or Tico's face: only a live reply moves, even with the phone bar hidden by the keyboard.
    `decorative` beside the name already (a message's line of who and when): a screen reader hears the name once. */
export function Face({ who, size, live, decorative }: { who: Who; size: AvatarSize; live?: LiveRun; decorative?: boolean }) {
  if (who.kind !== 'tico') return <Avatar kind={who.kind} name={who.name} hue={who.hue} size={size} live={!!live} decorative={decorative} />;
  const d = Math.round(size * 0.86);
  return <Avatar kind="agent" name={who.name} size={size} live={!!live} decorative={decorative} dot={live ? <Dot size={d} state={live.ended ? 'rest' : dotFor(live)} /> : <Dot size={d} still />} />;
}

/** The face in a message's line of who and when, before the name: the words start at the chat's own edge. Drawn at 22,
    which has initials (a 16 has none: a blank tile), and set a little smaller in its line (conversation.css). */
const META_FACE = 22;
/** Tico's own face, the Dot, needs no letters: it stays at 16 in the line. */
const metaFace = (who: Who): AvatarSize => (who.kind === 'tico' ? 16 : META_FACE);

const hueOf = (s: string) => {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360;
  return h;
};


/**
 * Who said it. Tico's own sheet speaks as Tico. A name is what the message carries, else `known` (the directory's name
 * for the sender, which a row from the stream or a reply being written needs), else the agent's slug in words. `hue`:
 * the directory's colour for the sender, so their face here is the one they have everywhere; else one from their id.
 */
export function whoOf(m: Pick<ChatMessage, 'sender_id' | 'sender_name'>, variant: Variant, me: string | undefined, known?: string, hue?: number): Who {
  const actor = m.sender_id ?? '';
  const h = hue ?? hueOf(actor);
  if (actor && actor === me) return { name: 'You', kind: 'person', hue: h };
  if (actor.startsWith('bot:') || isTico(actor)) {
    if (variant === 'tico' || isTico(actor)) return { name: TICO_NAME, kind: 'tico', hue: 0 };
    return { name: m.sender_name || known || agentWords(actor), kind: 'agent', hue: h };
  }
  return { name: m.sender_name || known || 'Person', kind: 'person', hue: h };
}

/** Who wrote a person's message for them (refs.via, backend/hubdb.py add_message): none when they wrote it themselves. */
const VIA: Record<string, string> = { assistant: 'Assistant', botops: 'Agent Ops', 'tools-owner': 'Tools Owner', token: 'API' };
export function viaOf(m: Pick<ChatMessage, 'refs'>): string | null {
  const via = m.refs?.via;
  if (typeof via !== 'string' || !via) return null;
  return Object.hasOwn(VIA, via) ? VIA[via]! : via.startsWith('automation:') ? 'automation' : null;
}

/* ---------------------------------------------------------------- parts inside a message */

const MD_PICTURE = /!\[([^\]]*)\]\((\/api\/[^()\s]+)\)/g;

/** Every picture a message holds, in the order it reads: those in its text, then its attached ones. */
export function picturesOf(m: Pick<ChatMessage, 'body' | 'refs' | 'pending' | 'deleted'>): Picture[] {
  if (m.pending || m.deleted) return [];
  const inText = [...(m.body ?? '').matchAll(MD_PICTURE)].map((x) => ({ src: x[2]!, name: x[1] || 'Picture' }));
  const attached = (m.refs?.attachments ?? []).flatMap((f) => {
    const own = isPicture(f) ? ownFile(f) : null;
    return own ? [{ src: own.href, name: f.title?.trim() || f.name || 'Picture' }] : [];
  });
  return [...inText, ...attached];
}

/** A message's pictures open full size over the page, not in a new tab; the arrows walk the message's others. */
function usePictures(m: ChatMessage) {
  const [at, setAt] = useState<number | null>(null);
  const pictures = picturesOf(m);
  const openAt = (src: string) => {
    const i = pictures.findIndex((p) => p.src === src);
    if (i >= 0) setAt(i);
    return i >= 0;
  };
  // A picture drawn in the text is an <img> the Markdown made: a click on it opens it.
  const onClick = (e: MouseEvent) => {
    const img = (e.target as Element).closest?.('img.md-img');
    if (img && openAt(img.getAttribute('src') ?? '')) e.preventDefault();
  };
  const viewer = pictures.length ? <PictureViewer pictures={pictures} at={at} onAtChange={setAt} /> : null;
  return { openAt, onClick, viewer };
}

/** Past this many characters a message is a report: Read shows it full screen as a page. */
const LONG = 1500;
/** Past this many lines, as drawn, a message folds at that height, with "Read all ›" opening it full screen (R1). */
export const FOLD_LINES = 40;

/** How many lines the element folds at: `--msg-fold-lines` when set to a positive number, else FOLD_LINES. */
function foldLines(style: CSSStyleDeclaration): number {
  const raw = style.getPropertyValue('--msg-fold-lines').trim();
  const custom = raw ? Number(raw) : NaN;
  return Number.isFinite(custom) && custom > 0 ? custom : FOLD_LINES;
}

/** How tall the element's fold limit is, in px (its line height; 1.5 × its size when it says "normal"). */
function foldHeight(el: HTMLElement): number {
  const style = getComputedStyle(el);
  const line = parseFloat(style.lineHeight);
  return foldLines(style) * (Number.isFinite(line) ? line : (parseFloat(style.fontSize) || 16) * 1.5);
}

/** The fewest characters a drawn line holds, in the narrowest column (a phone's bubble). */
const NARROW_LINE = 24;
/** Under this many lines counted that way, words cannot reach FOLD_LINES as drawn, headings and paragraph gaps
    included. */
const SURE_SHORT = 24;

/** Whether the words could be drawn past FOLD_LINES lines, by their text alone: most messages are a few short lines
    and are never measured. A picture, a table or a code block may be taller than its text says, so it is measured. */
export function mayFold(words: string): boolean {
  if (!words) return false;
  if (/!\[|```|~~~|^\s*\|/m.test(words)) return true;
  let lines = 0;
  for (const line of words.split('\n')) {
    lines += Math.max(1, Math.ceil(line.length / NARROW_LINE));
    if (lines >= SURE_SHORT) return true;
  }
  return false;
}

/** Whether the words as drawn are past FOLD_LINES lines: measured once drawn, and again as the column's width or the
    words change (a phone turned, a message edited, a picture loaded). Words too short to fold (mayFold) take no ref,
    no measuring and no observer: a chat's scroll mounts rows without a style read or a second draw each. */
function useOverflow(words: string): [((el: HTMLDivElement | null) => void) | undefined, boolean] {
  const can = mayFold(words);
  const [el, setEl] = useState<HTMLDivElement | null>(null);
  const [over, setOver] = useState(false);
  useLayoutEffect(() => {
    if (!el || !can) return;
    const measure = () => setOver(el.scrollHeight > foldHeight(el) + 1);
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    // the words' own box grows with them while the fold holds the frame's height still: both are watched
    const watch = new ResizeObserver(measure);
    watch.observe(el);
    if (el.firstElementChild) watch.observe(el.firstElementChild);
    return () => watch.disconnect();
  }, [el, words, can]);
  return [can ? setEl : undefined, can && over];
}

/** The first web address the words name, for Open link on a long press. */
const firstLink = (text: string): string | null => /https?:\/\/[^\s)>\]]+/.exec(text)?.[0] ?? null;

/** A long message as a page of its own, in the full-screen layer: its words at a reading measure. */
function Reading({ text, title, onClose }: { text: string; title: string; onClose: () => void }) {
  return (
    <Viewer open onClose={onClose} title={title}>
      <div className="vw-scroll">
        <div className="msg msg-read">
          <div className="msg-main">
            <Markdown text={richText(text)} compact link={linkRender} />
          </div>
        </div>
      </div>
    </Viewer>
  );
}

const slackHref = (m: ChatMessage) => {
  const link = m.refs?.slack?.permalink;
  return typeof link === 'string' && /^https:\/\//.test(link) ? link : null;
};
const slackChannel = (m: ChatMessage) => (m.refs?.slack?.channel_name ? `#${m.refs.slack.channel_name.replace(/^#/, '')}` : '');

/** Said in Slack: where, as a link to the message there. The owner reads the whole Slack thread here instead. A message
    carried by a linked Slack channel keeps only its channel and time there (backend/modules/channels/slack/slack_threads.py): the mark then
    stands without a link. */
function FromSlack({ m, onRead }: { m: ChatMessage; onRead: () => void }) {
  const { data: me } = useQuery(meQuery);
  if (!fromSlack(m)) return null;
  const href = slackHref(m);
  const readable = me?.role === 'owner' && !!slackPlaceOf(m);
  const where = slackChannel(m) ? `Slack ${slackChannel(m)}` : 'Slack';
  if (!readable && !href)
    return (
      <span className="fold">
        <Icon name="threads" />
        <span>{where}</span>
      </span>
    );
  if (!readable)
    return (
      <a className="fold msg-from" href={href!} target="_blank" rel="noreferrer" title="Open in Slack">
        <Icon name="popout" />
        <span>{where}</span>
      </a>
    );
  return (
    <button type="button" className="fold msg-from" onClick={onRead}>
      <Icon name="threads" />
      <span>{where}</span>
    </button>
  );
}

const slackTime = (ts: string) => {
  const t = Number(ts) * 1000;
  return Number.isFinite(t) ? clock(new Date(t).toISOString()) : '';
};

/** The Slack thread a message came from, every message in full, as the server keeps it. */
function SlackThread({ place, m, onClose }: { place: SlackPlace; m: ChatMessage; onClose: () => void }) {
  const q = useQuery(slackThreadQuery(place));
  // a refusal hides the lines already read too (faultHides)
  const lines = (faultHides(q) ? undefined : q.data) ?? [];
  const link = slackHref(m) ?? lines[0]?.url ?? null;
  return (
    <Dialog
      open
      onOpenChange={(next) => !next && onClose()}
      title="Slack thread"
      description={slackChannel(m) || undefined}
      actions={
        <>
          {link && /^https:\/\//.test(link) && (
            <a className="btn" href={link} target="_blank" rel="noreferrer">
              Open in Slack
            </a>
          )}
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        </>
      }
    >
      {q.isPending ? (
        <SkeletonRows rows={3} />
      ) : faultHides(q) ? (
        <ReadFault what="The Slack thread" reads={[q]} />
      ) : lines.length === 0 ? (
        <Empty title="No messages" />
      ) : (
        <div className="st-list">
          {lines.map((l) => (
            <div key={l.event_id} className="msg">
              <div className="msg-main">
                <div className="msg-meta">
                  <Avatar kind="person" name={l.author || 'Slack'} size={META_FACE} decorative />
                  <b>{l.author || 'Slack'}</b>
                  <time>{slackTime(l.ts)}</time>
                </div>
                <p className="st-text">{l.deleted ? 'Removed' : l.text}</p>
              </div>
            </div>
          ))}
        </div>
      )}
    </Dialog>
  );
}

/** "3 steps · 21s": the work behind a reply. */
function Steps({ run }: { run: ChatMessage['run'] }) {
  if (!run?.steps) return null;
  return (
    <span className="fold">
      <Icon name="chevron" />
      <span>{run.steps === 1 ? '1 step' : `${run.steps} steps`}</span>
      {run.took_s != null && <time>{took(run.took_s)}</time>}
    </span>
  );
}

/** The live browsers a message that asks `me` shows (`refs.shows`, `browser:<tool>/<account>`, on a comment whose
    `refs.asks` names them): an agent that needs the person to sign in or finish a step by hand asks with one
    (backend/browser_commands.py). The server opens it only while that ask still waits on them. */
export function browsersOf(m: Pick<ChatMessage, 'refs' | 'deleted'>, me: string | undefined): { tool: string; account: string }[] {
  const shows = m.deleted || !me || m.refs?.asks !== me ? [] : m.refs?.shows;
  if (!Array.isArray(shows)) return [];
  return shows.flatMap((s) => {
    const [tool, account] = typeof s === 'string' && s.startsWith('browser:') ? s.slice(8).split('/') : [];
    return tool && account ? [{ tool, account }] : [];
  });
}

// Loaded when first opened: the live view is the team feature's, and the chat never imports a feature up front.
const BrowserDialog = lazyRetry(() => import('@/features/team/exports').then((m) => ({ default: m.BrowserDialog })));

/** Open the live browser a message asks the person to use, in place. */
function Browsers({ m, me }: { m: ChatMessage; me: string | undefined }) {
  const [open, setOpen] = useState<{ tool: string; account: string } | null>(null);
  const shown = browsersOf(m, me);
  if (!shown.length) return null;
  return (
    <div className="msg-browsers">
      {shown.map((b) => (
        <Button key={`${b.tool}/${b.account}`} icon="globe" onClick={() => setOpen(b)}>
          Open browser
        </Button>
      ))}
      {open && (
        <Suspense fallback={null}>
          <BrowserDialog tool={open.tool} account={open.account} title={(m.body ?? '').split('\n')[0]?.trim().slice(0, 120) || 'Browser'} onClose={() => setOpen(null)} />
        </Suspense>
      )}
    </div>
  );
}

/** Whether a message shows its reader the live Connect Google card (`refs.shows`, `connect:google`,
    backend/connect_cards.py): to any person who reads it but its sender, question or not, until it is deleted. The
    card reads the reader's own Google state, so it never offers a button that does not work for them. */
export function connectsGoogle(m: Pick<ChatMessage, 'refs' | 'deleted' | 'sender_id'>, me: string | undefined): boolean {
  const shows: unknown = m.refs?.shows;
  return !m.deleted && !!me?.startsWith('human:') && m.sender_id !== me && Array.isArray(shows) && shows.includes('connect:google');
}

// Loaded when first shown: the card is the library feature's, and the chat never imports a feature up front.
const InlineGoogleConnect = lazyRetry(() => import('@/features/library/exports').then((m) => ({ default: m.InlineGoogleConnect })));

/** The mail setups whose Confirm card a message shows its reader (`refs.shows`, `mail_setup:<id>`,
    backend/connect_cards.py): to any person who reads it but its sender, until it is deleted. Each card reads the
    setup with the reader's own rights, so one they may not read says in one line that it cannot be opened. */
export function mailSetupsShown(m: Pick<ChatMessage, 'refs' | 'deleted' | 'sender_id'>, me: string | undefined): string[] {
  return cardsShown(m, me, 'mail_setup:');
}

/** The ids of one kind of card (`<prefix><id>` in `refs.shows`) a message shows its reader. */
function cardsShown(m: Pick<ChatMessage, 'refs' | 'deleted' | 'sender_id'>, me: string | undefined, prefix: string): string[] {
  const shows: unknown = m.refs?.shows;
  if (m.deleted || !me?.startsWith('human:') || m.sender_id === me || !Array.isArray(shows)) return [];
  return shows.filter((s): s is string => typeof s === 'string' && s.startsWith(prefix) && s.length > prefix.length).map((s) => s.slice(prefix.length));
}

// Loaded when first shown, as the Google card is: the card is the settings feature's.
const MailSetupCard = lazyRetry(() => import('@/features/settings/exports').then((m) => ({ default: m.MailSetupCard })));
const MailMandateCard = lazyRetry(() => import('@/features/settings/exports').then((m) => ({ default: m.MailMandateCard })));

/** The Connect Google card a message shows, in place. */
function ConnectCards({ m, me }: { m: ChatMessage; me: string | undefined }) {
  const setups = mailSetupsShown(m, me);
  const mandates = cardsShown(m, me, 'mail_mandate:');
  if (!connectsGoogle(m, me) && !setups.length && !mandates.length) return null;
  return (
    <Suspense fallback={null}>
      {connectsGoogle(m, me) && <InlineGoogleConnect />}
      {setups.map((id) => (
        <MailSetupCard key={id} id={id} />
      ))}
      {mandates.map((id) => (
        <MailMandateCard key={id} id={id} />
      ))}
    </Suspense>
  );
}

const ASKED: Record<string, string> = {
  done: 'Done',
  running: 'Doing it now',
  failed: 'Did not work',
  canceled: 'Turned down',
  expired: 'Expired',
  invalidated: 'No longer valid',
  withdrawn: 'Withdrawn',
  outcome_unknown: 'Outcome unknown',
};

/** An agent asks first: the filled button names the act, "Not now" turns it down. Answered, one quiet line. */
/** What a card's change writes, when its body is the person's own words: an Inbox Rules card shows the whole new text,
 * line by line, or that it clears them, so nothing is confirmed unseen (the server's description names only the act). */
export function proposalSteps(p: Pick<Card, 'method' | 'path' | 'body'>): ConfirmStep[] {
  if (p.method !== 'PUT' || p.path !== '/api/v2/inbox/rules') return [];
  const rules = typeof p.body?.rules === 'string' ? p.body.rules : '';
  const lines = rules.split('\n').map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return [{ icon: 'rules', title: 'No rules', detail: 'Nothing in your Inbox is ranked or hidden by a rule' }];
  return lines.map((title) => ({ icon: 'rules', title }));
}

/** A new API token, shown once to the person who tapped its card: copy it now, it is not kept anywhere. */
function ShownToken({ once }: { once: ShownOnce }) {
  const token = once.token ?? '';
  return (
    <section className="ask" aria-label="Your new API token">
      <div className="ask-head t-label-2">
        <span>Your new API token{once.label ? ` “${once.label}”` : ''}</span>
      </div>
      <p className="ask-note">Copy it now: it is shown once, here, and never again.</p>
      <div className="ask-secret">{token}</div>
      <div className="ask-row">
        <Button variant="primary" onClick={() => copy(token)}>
          Copy
        </Button>
      </div>
    </section>
  );
}

function Proposal({ aid }: { aid: string }) {
  const { data } = useQuery(proposalQuery(aid));
  const yes = useAction('conversation.confirm');
  const no = useAction('conversation.cancel');
  const reconcile = useAction('conversation.reconcile');
  // Only in this card's own state, gone when it closes: reopening the card never shows the token again.
  const [once, setOnce] = useState<ShownOnce | null>(null);
  if (once?.token) return <ShownToken once={once} />;
  if (!data) return null;
  if (data.status === 'outcome_unknown') {
    const note =
      data.result?.error ||
      'The outcome could not be confirmed after an interruption. Check the target before retrying.';
    return (
      <div data-target={`proposal:${aid}`}>
        <section className="ask" aria-label="Proposal outcome unknown">
          <div className="ask-head t-label-2">
            <Dot state="wait" size={12} />
            <span>Outcome unknown: {data.description || data.summary}</span>
          </div>
          <p className="ask-note">{note}</p>
          <div className="ask-row">
            <Button
              variant="primary"
              busy={reconcile.pending}
              onClick={() => reconcile.run({ action: aid, resolution: 'check' })}
            >
              Check again
            </Button>
            <Button
              disabled={reconcile.pending}
              onClick={() => reconcile.run({ action: aid, resolution: 'acknowledge_done' })}
            >
              Already applied
            </Button>
            <Button
              disabled={reconcile.pending}
              onClick={() => reconcile.run({ action: aid, resolution: 'acknowledge_failed' })}
            >
              Not applied
            </Button>
          </div>
        </section>
      </div>
    );
  }
  if (data.status !== 'pending') return <p className="ask-said">{ASKED[data.status] ?? data.status}</p>;
  return (
    <div data-target={`proposal:${aid}`}>
      <ConfirmCard
        mark={<Dot state="wait" size={12} />}
        question={data.description || data.summary}
        steps={[...proposalSteps(data), ...(data.listed ?? []).map((title) => ({ icon: 'tasks' as const, title }))]}
        act={data.summary}
        busy={yes.pending || no.pending}
        onAct={() => void yes.run({ action: aid }).then(() => setOnce(takeShownOnce(aid)))}
        onNotNow={() => no.run({ action: aid })}
        notNow={data.decline}
      />
    </div>
  );
}

/* ---------------------------------------------------------------- lines */

export interface MessageProps {
  m: ChatMessage;
  variant: Variant;
  me: string | undefined;
  /** Same sender as the row above: no face, no name. */
  cont?: boolean;
  onRetry?: (m: ChatMessage) => void;
  /** What to draw in place of its text (a call's card), or nothing for a plain message. */
  card?: (m: ChatMessage) => ReactNode;
  /** What to draw under its words when someone else wrote it (Tico's approval card). */
  below?: (m: ChatMessage) => ReactNode;
  /** Reply to it: the quote goes above the box. Left out where the person cannot write. */
  onReply?: (m: ChatMessage) => void;
  /** What it answers, drawn above it. */
  quote?: ReplyQuote | null;
  /** Go to the message a quote names. */
  onQuote?: (id: string) => void;
  /** It asks the person something still open (R2): the amber dot before the name. */
  turn?: boolean;
  /** Under its words, whoever wrote it: what answering its ask takes (R2). */
  ask?: ReactNode;
}

const copy = (text: string) =>
  void copyText(text).then((ok) =>
    ok ? toast({ text: 'Copied' }) : toast({ text: "Couldn't copy", kind: 'failed' }),
  );

/**
 * On a phone there is no hover: a long press on a message opens its actions as a sheet, the same ones a computer
 * shows on it (Reply), and Copy, since the press takes the place of selecting the text.
 */
function Held({ text, reply, read, withdraw = null, children }: { text: string; reply: (() => void) | null; read: (() => void) | null; withdraw?: (() => void) | null; children: ReactElement }) {
  const cards = useCards();
  if (!cards || (!text && !reply)) return children;
  const link = firstLink(text);
  return (
    <ContextMenu
      items={
        <>
          {text && <MenuItem icon="copy" label="Copy" onSelect={() => copy(text)} />}
          {reply && <MenuItem icon="reply" label="Reply" onSelect={reply} />}
          {link && <MenuItem icon="popout" label="Open link" onSelect={() => void window.open(link, '_blank', 'noopener,noreferrer')} />}
          {read && <MenuItem icon="expand" label="Read" onSelect={read} />}
          {withdraw && <MenuItem icon="bell" label="Withdraw @" onSelect={withdraw} />}
        </>
      }
    >
      {children}
    </ContextMenu>
  );
}

/** How long Copy shows its check after a copy. */
const COPIED_MS = 1500;

/** Copy on the hover row: the message's words as written. A copy turns the icon into a check for a moment, with no
    pop-up over the chat; only a refusal says so ("Couldn't copy"). A touch screen hides it (conversation.css): the long
    press has Copy there. */
function CopyAct({ text }: { text: string }) {
  // which copy the check stands for: each success shows its own full COPIED_MS, and a refusal clears it at once
  const [copied, setCopied] = useState(0);
  useEffect(() => {
    if (!copied) return;
    const t = setTimeout(() => setCopied(0), COPIED_MS);
    return () => clearTimeout(t);
  }, [copied]);
  const press = () =>
    void copyText(text).then((ok) => {
      if (ok) setCopied((n) => n + 1);
      else {
        setCopied(0);
        toast({ text: "Couldn't copy", kind: 'failed' });
      }
    });
  return (
    <>
      <IconButton className="msg-copy" icon={copied ? 'check' : 'copy'} label="Copy message" size="sm" quiet onClick={press} />
      <span className="sr-only" role="status">
        {copied ? 'Copied' : ''}
      </span>
    </>
  );
}

/** Copy, Read for a long one, and Reply, on the message under the pointer (a phone has the long press instead). */
function Acts({ text, reply, read, withdraw = null }: { text: string; reply: (() => void) | null; read: (() => void) | null; withdraw?: (() => void) | null }) {
  if (!text && !reply && !read && !withdraw) return null;
  return (
    <div className="msg-acts">
      {text && <CopyAct text={text} />}
      {read && <IconButton icon="expand" label="Read" size="sm" quiet onClick={read} />}
      {withdraw && <IconButton icon="bell" label="Withdraw @" size="sm" quiet onClick={withdraw} />}
      {reply && <IconButton icon="reply" label="Reply" size="sm" quiet onClick={reply} />}
    </div>
  );
}

/** Whether words @ someone: what Withdraw @ takes back (the server answers 422 when nothing waits on anyone). */
export const atsSomeone = (words: string): boolean => /(^|[^\w@])@[\w.-]/.test(words);

/** Withdraw @ on a message of yours: its @s stop waiting on anyone and it leaves their Inbox; the message stays. */
function useWithdraw(m: ChatMessage, offered: boolean): (() => void) | null {
  const [busy, setBusy] = useState(false);
  if (!offered) return null;
  return () => {
    if (busy) return;
    setBusy(true);
    void withdrawMentions(m)
      .catch((e: unknown) => toast({ text: e instanceof ApiError ? e.message : "Couldn't withdraw", kind: 'failed' }))
      .finally(() => setBusy(false));
  };
}

/** The quiet line under a message whose author took back its @s. */
const Withdrawn = ({ m }: { m: ChatMessage }) => (m.withdrawn_at && !m.deleted ? <div className="msg-approval">Withdrawn</div> : null);

/** ↩ beside a message's time: Reply, always in view, on a phone too (R1). */
const ReplyAt = ({ reply }: { reply: (() => void) | null }) => (reply ? <IconButton className="msg-rpl" icon="reply" label="Reply" size="sm" quiet onClick={reply} /> : null);

/** Its words in a frame measured as drawn: past FOLD_LINES lines it folds at that height, with "Read all ›", which
    opens them full screen. */
function Folded({ frame, fold, onRead, children }: { frame: ((el: HTMLDivElement | null) => void) | undefined; fold: boolean; onRead: () => void; children: ReactNode }) {
  return (
    <>
      <div className={fold ? 'msg-body is-folded' : 'msg-body'} ref={frame}>
        {children}
      </div>
      {fold && (
        <button type="button" className="msg-readall" onClick={onRead}>
          Read all ›
        </button>
      )}
    </>
  );
}

/** What someone said. Yours sits in a bubble at the right under "You" (Tico's chat leaves it out) and who wrote it for
    you, if not you; a failed send says so and offers Retry. In a task's chat ↩ sits beside the time of each. */
/** The muted line under a reply to a Human approval ask: "Counted as approval", "Sent back" (with Undo for whoever
    wrote it), "Taken back", or "Not counted as approval yet" (backend/approval_asks.py). An Undo the server refuses (the
    task already moved on) says why in the line. */
export function ApprovalLine({ m }: { m: ChatMessage }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const a = m.approval;
  if (!a || m.deleted) return null;
  const undo = async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await undoApproval(m.id);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Not undone. Try again.');
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="msg-approval" role="status" data-target={`approval:${m.id}`}>
      <span>{a.line}</span>
      {a.can_undo && (
        <>
          <span aria-hidden="true"> · </span>
          <button type="button" className="line-act" onClick={() => void undo()} disabled={busy} aria-busy={busy || undefined}>
            Undo
          </button>
        </>
      )}
      {error && <span className="msg-approval-error"> · {error}</span>}
    </div>
  );
}

export function Message({ m, variant, me, cont, onRetry, card, below, onReply, quote, onQuote, turn = false, ask }: MessageProps) {
  const [reading, setReading] = useState(false);
  const [full, setFull] = useState(false);
  const sender = useActorIdentity(m.sender_id);
  const known = m.sender_name ? undefined : sender?.name;
  // a Warn rule's saved break asks its question in place of the warning line; a "Yes, block" folds the words away
  const ruled = useRuleBreaks(m.deleted ? undefined : m.rule_breaks);
  const body = m.body ?? '';
  const text = m.deleted ? 'Deleted' : unwarned(body);
  const named = namedMentions(text, useIdentities()?.byId);
  const shown = m.deleted ? null : card?.(m);
  // What Copy takes: the words as written, not a card drawn in their place.
  // folded by a "Yes, block", nothing copies or reads the words until Show message
  const words = m.deleted || m.pending || shown || ruled.folded ? '' : text.trim();
  const pics = usePictures(m);
  const place = reading ? slackPlaceOf(m) : null;
  const real = !m.pending && !m.deleted && !m.id.startsWith('tmp:');
  const reply = real && onReply ? () => onReply(m) : null;
  const withdraw = useWithdraw(m, real && !!me && m.sender_id === me && !m.withdrawn_at && m.kind !== 'ask' && atsSomeone(body));
  const quoted = quote && !m.deleted ? <Quote q={quote} me={me} onOpen={onQuote} /> : null;
  const [frame, long] = useOverflow(words);
  const fold = !!words && long;
  const read = fold || words.length > LONG ? () => setFull(true) : null;
  // In a task's chat ↩ is beside the time, never only on hover: the corner keeps Read alone.
  const inline = variant === 'task';
  const acts = inline ? null : reply;
  const md = <Markdown text={richText(named)} compact link={m.pending ? undefined : linkRender} />;
  // What opens over the page stays outside the long-pressed row: a press inside it is not a press on the message.
  const over = (
    <>
      {pics.viewer}
      {place && <SlackThread place={place} m={m} onClose={() => setReading(false)} />}
      {full && <Reading text={named} title={whoOf(m, variant, me, known, sender?.hue).name} onClose={() => setFull(false)} />}
    </>
  );
  if (m.pending || (me && m.sender_id === me)) {
    const failed = m.pending === 'failed' || m.pending === 'held';
    const via = viaOf(m);
    return (
      <>
        <Held text={words} reply={reply} read={read} withdraw={withdraw}>
          <div className={['msg', 'is-mine', cont && 'is-cont', failed && 'is-failed', m.pending === 'sending' && 'is-sending'].filter(Boolean).join(' ')} data-target={`message:${m.id}`}>
            <Acts text={words} reply={acts} read={read} withdraw={withdraw} />
            <div className="mine-col" onClick={pics.onClick}>
              {/* Tico's own chat names no one over your bubble: only who wrote it for you, if not you */}
              {!cont && variant === 'tico' && !via && <b className="sr-only">You</b>}
              {!cont && (variant !== 'tico' || via) && (
                <div className="msg-meta">
                  {variant !== 'tico' && <b>You</b>}
                  {via && <span className="msg-via">via {via}</span>}
                  {m.created_at && <time dateTime={m.created_at}>{clock(m.created_at)}</time>}
                  {inline && <ReplyAt reply={reply} />}
                </div>
              )}
              {quoted}
              {shown ??
                (text && (
                  <div className="bubble">
                    <Folded frame={frame} fold={fold} onRead={() => setFull(true)}>
                      {md}
                    </Folded>
                  </div>
                ))}
              {ask}
              <Shelf m={m} onPicture={pics.openAt} />
              <ApprovalLine m={m} />
              <Withdrawn m={m} />
              {/* one muted line under the bubble: "Not sent · Retry" (Retry sends it again, under its first key), or
                  "Held for a check" for a send a company rule holds */}
              {failed && (
                <div className="msg-fail" role="status">
                  <span>{m.pending === 'held' ? 'Held for a check' : `Not sent${m.sendError ? ` (${m.sendError})` : ''}${onRetry ? ' · ' : ''}`}</span>
                  {m.pending === 'failed' && onRetry && (
                    <button type="button" className="line-act" onClick={() => onRetry(m)}>
                      Retry
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>
        </Held>
        {over}
      </>
    );
  }
  const who = whoOf(m, variant, me, known, sender?.hue);
  const aid = typeof m.refs?.action === 'string' ? m.refs.action : null;
  return (
    <>
      <Held text={words} reply={reply} read={read}>
        <div className={['msg', cont && 'is-cont', turn && 'is-turn'].filter(Boolean).join(' ')} data-target={`message:${m.id}`}>
          <Acts text={words} reply={acts} read={read} />
          <div className="msg-main" onClick={pics.onClick}>
            {!cont && (
              <div className="msg-meta">
                {turn && <FlowMark size={8} className="msg-turn" label="Your turn" />}
                <Face who={who} size={metaFace(who)} decorative />
                <b>{who.name}</b>
                <time dateTime={m.created_at}>{clock(m.created_at)}</time>
                {inline && <ReplyAt reply={reply} />}
              </div>
            )}
            {quoted}
            {ruled.node}
            {/* a "Yes, block" folds all the message holds, its files and asks too, until Show message */}
            {!ruled.folded && (
              <>
                {shown ??
                  (text && (
                    <Folded frame={frame} fold={fold} onRead={() => setFull(true)}>
                      {md}
                    </Folded>
                  ))}
                {!m.deleted && below?.(m)}
                {!m.deleted && ask}
                <Steps run={m.run} />
                <Shelf m={m} onPicture={pics.openAt} />
                <ApprovalLine m={m} />
                <Withdrawn m={m} />
                {aid && <Proposal aid={aid} />}
                <Browsers m={m} me={me} />
                <ConnectCards m={m} me={me} />
                {m.refs?.slack && <FromSlack m={m} onRead={() => setReading(true)} />}
              </>
            )}
          </div>
        </div>
      </Held>
      {over}
    </>
  );
}

/** A time gone, compact: "4s", "1m 12s", "1h 3m". */
export function elapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

/** The time since `since`, between `before` and `after`, written again each second straight into the page: the row it
    sits in never draws again for it. Nothing while `since` is not a time. */
function Ticker({ since, before = '', after = '', className }: { since?: string; before?: string; after?: string; className?: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    const at = since ? Date.parse(since) : NaN;
    if (!el || !Number.isFinite(at)) return;
    const tick = () => void (el.textContent = `${before}${elapsed(Date.now() - at)}${after}`);
    tick();
    const t = setInterval(tick, 1000);
    return () => {
      clearInterval(t);
      el.textContent = '';
    };
  }, [since, before, after]);
  return <span ref={ref} className={className} />;
}

/** What a reply being written with no words yet says it is doing: that it got the message (and what it finishes first),
    its step ("Reading a task"), that it thinks, or "Working…" while no step is known. Its time is the row's clock. */
function doingWords(r: LiveRun): string {
  if (r.doing === 'wait') return r.label ? `Got it · ${r.label}` : 'Got it';
  if (r.label === THINKING) return 'Thinking…';
  return r.label && r.label !== 'Working' ? r.label : 'Working…';
}

/** A live row stands for a run of the server's only once its id is a run's, not a wait's or a send's own. */
const realRun = (run: string) => !run.startsWith('wait:') && !run.startsWith('sending:');

/** A reply being written: its text so far, or what it is doing and for how long, with the typing dots; from the moment
    the agent got the message (`doing: 'wait'`). Its steps open under it on a press (`Steps`); in an agent's DM
    (`stoppable`) a Stop asks its turn to stop; `queued`: a newer message waits for its next turn. The streaming words
    are drawn only: a screen reader is told that the agent got the message, or what it is doing. */
export function LiveRow({ r, variant, text, queued, stoppable }: { r: LiveRun; variant: Variant; text: string; queued?: boolean; stoppable?: boolean }) {
  // one run, one row: its start arriving mid-run moves its clock (Ticker) and keeps an open drawer and a Stop in flight
  return <Live key={r.run} r={r} variant={variant} text={text} queued={queued} stoppable={stoppable} />;
}

function Live({ r, variant, text, queued, stoppable }: { r: LiveRun; variant: Variant; text: string; queued?: boolean; stoppable?: boolean }) {
  const bot = useActorIdentity(r.bot);
  const who = whoOf({ sender_id: r.bot }, variant, undefined, bot?.name, bot?.hue);
  const [open, setOpen] = useState(false);
  const run = realRun(r.run) && !r.ended ? r.run : null;
  const doing = text ? '' : doingWords(r);
  const clock = r.doing !== 'wait' && !text;
  const dots = (
    <span className="typing">
      <i />
      <i />
      <i />
    </span>
  );
  return (
    <>
      <div className={['msg', 'is-live'].filter(Boolean).join(' ')} data-testid={`live:${r.run}`}>
        <div className="msg-main">
          <div className="msg-meta" aria-hidden="true">
            <Face who={who} size={metaFace(who)} live={r} decorative />
            <b>{who.name}</b>
          </div>
          <div className={text ? 'msg-body' : 'live-status'} aria-hidden="true">
            {text ? (
              <Markdown text={text} compact streaming tail={r.ended ? null : dots} />
            ) : (
              <p>
                {doing}
                {clock && <Ticker since={r.since} before=" · " className="live-clock" />}
                {dots}
              </p>
            )}
          </div>
          {queued && <p className="live-queued">Your newer message is queued for its next turn</p>}
          {run && (
            <div className="live-acts">
              <button type="button" className="line-act" aria-expanded={open} onClick={() => setOpen(!open)}>
                {open ? 'Hide steps' : 'Steps'}
              </button>
              {stoppable && <StopRun bot={r.bot} run={run} />}
            </div>
          )}
          {open && run && <RunSteps run={run} />}
        </div>
      </div>
      <span className="sr-only" role="status">
        {text ? '' : r.doing === 'wait' ? `${who.name} got your message` : `${who.name}: ${doing}`}
      </span>
    </>
  );
}

/** How often an open drawer reads its running run's new steps. */
const STEPS_EVERY_MS = 3000;

/** A running run's activity, read when its drawer opens and again every few seconds while it stays open: how many
    tool calls, its newest lines, and how long since the last. */
function RunSteps({ run }: { run: string }) {
  // a refused or missing run's steps are not read again; transient 5xx failures keep polling to recover
  const { data, isError } = useQuery({
    ...runActivityQuery(run),
    refetchInterval: (q) => {
      const status = (q.state.error as { status?: number } | null)?.status;
      return status === 403 || status === 404 ? false : STEPS_EVERY_MS;
    },
  });
  if (!data) return <p className="live-steps-none">{isError ? "Its steps can't be read here" : 'Reading its steps…'}</p>;
  const lastAt = data.lastAt ?? data.lines[data.lines.length - 1]?.at;
  return (
    <div className="live-steps">
      <p className="live-steps-head">
        {data.calls === 1 ? '1 step' : `${data.calls} steps`}
        {lastAt && <Ticker since={lastAt} before=" · last activity " after=" ago" />}
      </p>
      {data.lines.length > 0 && (
        <div className="live-steps-box">
          <ol>
            {data.lines.map((l) => (
              <li key={l.seq} className={l.failed ? 'is-failed' : undefined}>
                {l.what}
                {l.failed && ' · failed'}
              </li>
            ))}
          </ol>
        </div>
      )}
    </div>
  );
}

/** A finished turn left a command running on the agent's computer: said over the box of its DM, with a Stop. */
export function LeftRunningLine({ left }: { left: LeftRunning }) {
  return (
    <div className="live-acts" role="status">
      <span>Still running in the background</span>
      <StopRun bot={left.actor} run={left.run_id} asked={left.stopping} />
    </div>
  );
}

/** A Stop on a DM's live row: busy ("Stopping…") from the press until the run ends and its row goes; a refusal is said
    under it (only a person who manages the agent may stop it). `asked`: the server already has a Stop for it. */
function StopRun({ bot, run, asked = false }: { bot: string; run: string; asked?: boolean }) {
  const [pressing, setStopping] = useState(false);
  const stopping = pressing || asked;
  const [refused, setRefused] = useState('');
  // a second press before the busy state draws sends no second stop
  const pressed = useRef(false);
  const go = async () => {
    if (pressed.current) return;
    pressed.current = true;
    setStopping(true);
    setRefused('');
    try {
      await stopRun(bot, run);
    } catch (e) {
      pressed.current = false;
      setStopping(false);
      setRefused(e instanceof ApiError ? e.message : 'Not stopped. Try again.');
    }
  };
  return (
    <>
      <button type="button" className="line-act" disabled={stopping} aria-busy={stopping || undefined} onClick={() => void go()}>
        {stopping ? 'Stopping…' : 'Stop'}
      </button>
      {refused && (
        <span className="reply-err" role="alert">
          {refused}
        </span>
      )}
    </>
  );
}

/** The waits a person may sit out (a plan's usage limit): the line offers Wait beside its fix. */
const USAGE_LIMIT_CODES = new Set(['payer_wait', 'cooling_off']);

/** A Retry refusal that says only that the wake moved on (retried, superseded, answered, its task ended): the status
    read again says what it is now, so nothing more is said. */
const MOVED_ON = new Set(['moved_on', 'superseded', 'answered', 'ended', 'not_stopped']);

/**
 * "Stopped before replying", with Retry while the server says this reader may retry it (`retry`). Busy from the press
 * until the status moves on (the row goes when its wake is queued again); a refusal is said under the line, except one
 * that says the wake already moved on, which the status read again shows. The line is one per wake (its key): a
 * refusal stays while the status read again offers no Retry (a paused agent), and goes when another run of the wake can
 * be retried.
 */
function Stopped({ who, thread, retry }: { who: Who; thread?: string; retry?: WakeRetry }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [refused, setRefused] = useState<{ run: string; text: string } | null>(null);
  const can = !!retry && !!thread;
  const pressed = busy !== null && busy === retry?.run;
  const error = refused && (!retry || retry.run === refused.run) ? refused.text : '';
  const go = async () => {
    if (!can || pressed) return;
    setBusy(retry.run);
    setRefused(null);
    try {
      await retryWake(thread, retry.wake, retry.run);
    } catch (e) {
      setBusy(null);
      if (e instanceof ApiError && MOVED_ON.has(e.code)) return;
      setRefused({ run: retry.run, text: e instanceof ApiError ? e.message : 'Not retried. Try again.' });
    }
  };
  return (
    <div className="reply-stopped">
      <div className="did">
        <Face who={who} size={22} />
        <span className="did-words">
          <span role="status">{can ? 'Stopped before replying · ' : 'Stopped before replying'}</span>
          {can && (
            <button type="button" className="line-act" disabled={pressed} aria-busy={pressed || undefined} onClick={() => void go()}>
              Retry
            </button>
          )}
        </span>
      </div>
      {error && (
        <p className="reply-err" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

/** Where a reply ends without being one: something stops the agent (`stuck`, what), the message waits for the agent's
    next turn or digest (`deferred`), or its run ended with no reply ('none': it finished; 'failed': it stopped, its
    `wake`, with Retry while `retry` names the stopped run of `thread`). One line, so the person is never left waiting
    on nothing. */
export function ReplyLine({ bot, name, variant, why, detail, fix, code, until, thread, wake, retry }: { bot: string; name?: string; variant: Variant; why: 'none' | 'failed' | 'stuck' | 'deferred'; detail?: string; fix?: BotFix | null; code?: string | null; until?: string | null; thread?: string; wake?: string; retry?: WakeRetry }) {
  // the server's name for it, where this page has not read the agent
  const said = useActorIdentity(bot);
  const who = whoOf({ sender_id: bot }, variant, undefined, said?.name ?? (name || undefined), said?.hue);
  const [waiting, setWaiting] = useState(false);
  if (why === 'deferred') {
    const body = detail ? detail[0]!.toLowerCase() + detail.slice(1) : 'will see this on its next turn';
    const local = until ? fmtWhen(until) : '';
    const text = local ? `${who.name} ${body} (by ${local})` : `${who.name} ${body}`;
    return <DidLine text={text} face={<Face who={who} size={22} />} status />;
  }
  if (why === 'stuck') {
    if (waiting) return null;
    // The server writes the reset in UTC for agents; a person reads it in their own time.
    const local = until ? fmtWhen(until) : '';
    if (local && detail) detail = detail.replace(/\(resets [^)]*\)/, `(resets ${local})`);
    const line = <DidLine text={detail ? `${who.name} can't reply. ${detail}` : `${who.name} can't reply`} fault status />;
    // The one fix the server names (Switch model, Open Computers...), and Wait for a usage limit: it hides the line.
    const href = fix?.href ? (fix.href.startsWith('#/') ? (newAddressFor(fix.href) ?? fix.href) : fix.href) : null;
    const canWait = !!code && USAGE_LIMIT_CODES.has(code);
    const post = fix?.post;
    if (!href && !canWait && !post) return line;
    return (
      <div className="reply-stuck">
        {line}
        <div className="reply-fix">
          {href && fix && (
            <Link className="btn" href={href}>
              {fix.label === 'Fix' ? 'Fix it' : fix.label}
            </Link>
          )}
          {post && fix && (
            <Button
              onClick={() =>
                void api.post(post as ApiPath, {}).then(
                  () => setWaiting(true),
                  () => toast({ text: `${fix.label} didn't go through`, kind: 'failed' }),
                )
              }
            >
              {fix.label}
            </Button>
          )}
          {canWait && (
            <Button variant="quiet" onClick={() => setWaiting(true)}>
              Wait
            </Button>
          )}
        </div>
      </div>
    );
  }
  if (why === 'failed') return <Stopped key={wake ?? retry?.wake ?? ''} who={who} thread={thread} retry={retry} />;
  return <DidLine text={`${who.name} finished without replying`} face={<Face who={who} size={22} />} status />;
}
