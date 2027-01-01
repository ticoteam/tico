import { useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { reasonIn, run } from '@/actions';
import { Composer, Message, type ChatMessage } from '@/conversation';
import { configQuery, meQuery, selfHosted } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Menu, MenuItem, MenuRule } from '@/kit/Menu';
import { PictureViewer } from '@/kit/PictureViewer';
import { SkeletonRows } from '@/kit/Skeleton';
import { VirtualList } from '@/kit/VirtualList';
import { fmtDate, newId } from '@/lib';
import { ReadFault } from '@/pagekinds';
import { SUPPORT_CHAT } from './actions';
import { Diagnostics, type Attached } from './Diagnostics';
import {
  composeQuery,
  forgetUnsent,
  IMAGE_TYPES,
  IMAGES_NOTE,
  imageSrc,
  isOpen,
  readImages,
  refreshEvery,
  refreshQuery,
  takeImages,
  ticketsQuery,
  type ImageUpload,
  type Retry,
  type SupportImage,
  type SupportList,
} from './queries';
import './support.css';

const NAME = 'Tico support';
/* The conversation's Message tells the person's own rows by this id: support's list says "from person", not who. */
const YOU = 'support:you';
/* Who wrote a reply, as Tico support marks it (`by`): its AI, drawn as an agent, or a person on the team, drawn as a
   person. A reply it didn't mark keeps the team's name and is drawn as an agent too: never shown as a person's. The ids
   are this chat's own (`bot:` is what draws an agent, Message whoOf). */
const STAFF = {
  ai: { sender_id: 'bot:tico-support-ai', sender_name: 'Tico AI' },
  human: { sender_id: 'support:human', sender_name: 'Tico team' },
  unknown: { sender_id: 'bot:tico-support', sender_name: NAME },
} as const;
const STARTERS = ['An agent is stuck', 'Something on this page looks wrong'];
/* The last starter: a team on its own server asks about setup; one Tico hosts has a bill. */
const SETUP = 'Help me set up my server';
const BILL = 'A question about my bill';

const press = (id: string, input: unknown = {}) => run(id, input, { via: 'click' });

/** Tico support's face (pages/8-settings more.js supAv): the help mark in a grey circle. */
export function SupportFace({ size }: { size: 22 | 28 }) {
  return (
    <span className={`av av-${size} is-person sup-av`} aria-hidden="true">
      <Icon name="help" />
    </span>
  );
}

/** A message's image as drawn: from the image route once delivered, from the bytes it was sent with until then. */
interface Pic {
  src: string;
  name: string;
}

interface Row {
  m: ChatMessage;
  diag: boolean;
  pics: Pic[];
  /** Its ticket is still open (queries.ts isOpen). */
  open: boolean;
  retry?: Retry;
}

type Item = { k: 'day'; key: string; label: string } | { k: 'msg'; key: string; row: Row; cont: boolean };

/** Delivered, from the image route; not yet, from what the send holds to retry with. */
const picsOf = (ticket: string, kept: SupportImage[] | undefined, retry: Retry | undefined, pending: boolean): Pic[] =>
  pending
    ? (retry?.images ?? []).map((i: ImageUpload) => ({ src: `data:${i.type};base64,${i.data}`, name: i.name }))
    : (kept ?? []).map((i) => ({ src: imageSrc(ticket, i.id), name: i.name }));

/** A message's images as thumbnails; a delivered one opens full size over the page. */
function Pictures({ pics, mine }: { pics: Pic[]; mine: boolean }) {
  const [at, setAt] = useState<number | null>(null);
  const local = pics.some((p) => p.src.startsWith('data:'));
  return (
    <div className={mine ? 'sup-pics is-mine' : 'sup-pics'}>
      {pics.map((p, i) =>
        local ? (
          <img key={p.src.slice(-32) + i} src={p.src} alt={p.name} />
        ) : (
          <button key={p.src} type="button" aria-label={p.name} onClick={() => setAt(i)}>
            <img src={p.src} alt={p.name} loading="lazy" />
          </button>
        ),
      )}
      {!local && <PictureViewer pictures={pics} at={at} onAtChange={setAt} />}
    </div>
  );
}

const onlyPics = (row: Row) => !row.m.body?.trim() && row.pics.length > 0;

/** A message of images alone: your own in a bubble of thumbnails. */
function PicsOnly({ row }: { row: Row }) {
  const mine = row.m.sender_id === YOU;
  const pics = <Pictures pics={row.pics} mine={mine} />;
  return mine ? <div className="bubble sup-only">{pics}</div> : pics;
}

/** Every ticket's messages as one conversation, oldest first; a ticket's first message is the person's. */
function linesOf(list: SupportList): Item[] {
  const rows: (Row & { order: number })[] = [];
  for (const t of list.tickets) {
    const open = isOpen(t);
    // The server stores the opener with subsecond precision. HQ replies use whole seconds.
    // Keep each ticket in delivery order while merging tickets, without changing the displayed timestamps.
    let order = Date.parse(t.created_at) || 0;
    rows.push({
      order,
      m: { id: `t:${t.id}`, sender_id: YOU, body: t.message, created_at: t.created_at, ...(t.pending && { pending: t.pending }) },
      diag: !!t.sent?.diagnostics,
      pics: picsOf(t.id, t.images, t.retry, !!t.pending),
      open,
      ...(t.retry && { retry: t.retry }),
    });
    for (const m of t.messages ?? []) {
      const mine = m.from !== 'staff';
      order = Math.max(order, Date.parse(m.created_at) || 0);
      rows.push({
        order,
        m: { id: `m:${t.id}:${m.id}`, ...(mine ? { sender_id: YOU, sender_name: NAME } : STAFF[m.by ?? 'unknown']), body: m.body, created_at: m.created_at, ...(m.pending && { pending: m.pending }) },
        diag: mine && !!m.has_diagnostics,
        pics: picsOf(t.id, m.images, m.retry, !!m.pending),
        open,
        ...(m.retry && { retry: m.retry }),
      });
    }
  }
  rows.sort((a, b) => a.order - b.order);
  const out: Item[] = [];
  let day = '';
  let who = '';
  for (const row of rows) {
    const d = fmtDate(row.m.created_at ?? '');
    if (d && d !== day) {
      out.push({ k: 'day', key: `day:${row.m.id}`, label: d });
      day = d;
      who = '';
    }
    out.push({ k: 'msg', key: row.m.id, row, cont: who === row.m.sender_id });
    who = row.m.sender_id ?? '';
  }
  return out;
}

/** The chat with Tico support (pages/8-settings more.js support): its head, the facts support needs, the conversation
    and the box. The root draws it in its popover over any page while it is open (open.ts). */
export function SupportChat() {
  const list = useQuery(ticketsQuery);
  const on = list.data?.enabled === true;
  const items = list.data ? linesOf(list.data) : [];
  // Delivered, on a ticket still open, and nothing from Tico support after it: a reply is what comes next.
  const last = items.findLast((it) => it.k === 'msg');
  const waiting = on && !!last?.row.open && last.row.m.sender_id === YOU && !last.row.m.pending;
  const refresh = useQuery({ ...refreshQuery, enabled: on, refetchInterval: refreshEvery(waiting) });
  const compose = useQuery({ ...composeQuery, enabled: on });
  const { data: config } = useQuery(configQuery);
  const { data: me } = useQuery(meQuery);
  const [attached, setAttached] = useState<Attached | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState('');
  const [fill, setFill] = useState<{ text: string } | null>(null);
  // a file that is not an image within the limits was left out of the box
  const [refused, setRefused] = useState(false);
  const takeFiles = (current: readonly File[], adding: readonly File[]) => {
    const { files, refused: out } = takeImages(current, adding);
    setRefused(out);
    return files;
  };

  // Every reply on screen is read; one that could not be marked waits for the chat to open again.
  const tried = useRef(new Set<string>());
  const unreadIds = (list.data?.tickets ?? [])
    .filter((t) => t.unread && !t.pending)
    .map((t) => `${t.id}:${t.messages?.length ?? 0}`)
    .join(',');
  useEffect(() => {
    if (!unreadIds || document.visibilityState !== 'visible') return;
    for (const mark of unreadIds.split(',')) {
      if (tried.current.has(mark)) continue;
      tried.current.add(mark);
      void press('support.markRead', { ticket: mark.slice(0, mark.lastIndexOf(':')) });
    }
  }, [unreadIds]);

  /* A retry goes again with its own key, to where it went first: a new conversation sent again stays one. A send with
     images answers whether the box may clear: one that failed keeps its words and images there, with the reason. */
  const send = async (text: string, files: readonly File[], retry?: Retry): Promise<boolean> => {
    setError('');
    setRefused(false);
    const key = retry?.key ?? newId();
    const diagnostics = retry ? retry.diagnostics : attached?.bundle.id;
    const edited = retry ? retry.edited : attached?.edited;
    const ticket = retry?.to;
    let images: ImageUpload[] = retry?.images ?? [];
    if (!retry && files.length) {
      try {
        images = await readImages(files);
      } catch {
        setError('Not sent. Could not read the image.');
        return false;
      }
    }
    const message = text;
    if (!message && !images.length) return true;
    const had = attached;
    if (!retry) setAttached(null);
    const r = images.length
      ? await press('support.sendImages', { message, key, images, ...(ticket && { ticket }), ...(diagnostics && { diagnostics }), ...(edited !== undefined && { edited }) })
      : diagnostics
      ? await press('support.sendDiagnostics', { message, key, diagnostics, ...(ticket && { ticket }), ...(edited !== undefined && { edited }) })
      : ticket === 'new'
        ? await press('support.newTicket', { message, key })
        : await press('support.send', { message, key, ...(ticket && { ticket }) });
    if (r.ok) return true;
    if (r.error?.startsWith('images_unsent')) {
      // the words went; the images wait in the chat as not sent, with Retry
      setError(`Images not sent. ${reasonIn(r) ?? 'Try again.'}`);
      return true;
    }
    setError(`Not sent. ${reasonIn(r) ?? 'Try again.'}`);
    if (retry || !files.length) return true;
    forgetUnsent(key);
    setAttached(had);
    return false;
  };

  const head = (
    <header className="side-head" data-target={`chat:${SUPPORT_CHAT}`}>
      <SupportFace size={28} />
      <b>{NAME}</b>
      <span className="grow" />
      {on && (
        <Menu trigger={<IconButton icon="more" label="More" quiet />}>
          <MenuItem label="Attach diagnostics" icon="file" onSelect={() => setReviewing(true)} />
          {list.data?.tickets.length ? (
            <>
              <MenuRule />
              <MenuItem label="Delete chat history" onSelect={() => setAsking(true)} />
            </>
          ) : null}
        </Menu>
      )}
      <IconButton icon="close" label="Close" quiet onClick={() => press('support.close')} />
    </header>
  );

  if (!list.data) {
    return (
      <>
        {head}
        {list.isError ? (
          <ReadFault what="Tico support" reads={[list]} />
        ) : (
          <div className="chat-body">
            <SkeletonRows rows={4} label="Loading Tico support" />
          </div>
        )}
      </>
    );
  }
  if (!on) {
    return (
      <>
        {head}
        <Empty icon="offline" title="Tico support is off on this server" text="Everything else works without it." />
      </>
    );
  }

  const company = config?.company_name || config?.app_name;
  const version = compose.data?.version;
  const own = selfHosted(config);
  // the reply email a new ticket carries (queries.ts sendOnce); without one, replies show only here
  const email = compose.data?.email || me?.email;
  return (
    <>
      {head}
      {(company || version) && (
        <div className="sup-facts">
          <Facts>
            {company && <LabelValue label="Company">{company}</LabelValue>}
            {version && <LabelValue label="Version">{version}</LabelValue>}
          </Facts>
        </div>
      )}
      {items.length ? (
        <VirtualList
          items={items}
          getKey={(it) => it.key}
          estimateSize={64}
          measure
          anchor="end"
          role="log"
          label={`Chat with ${NAME}`}
          className="chat-body"
          renderItem={(it) =>
            it.k === 'day' ? (
              <div className="day">
                <span>{it.label}</span>
              </div>
            ) : (
              <>
                <Message
                  m={it.row.m}
                  variant="side"
                  me={YOU}
                  cont={it.cont}
                  onRetry={it.row.retry ? (m) => void send(m.body ?? '', [], it.row.retry) : undefined}
                  // images and no words: the thumbnails are the message
                  card={onlyPics(it.row) ? () => <PicsOnly row={it.row} /> : undefined}
                />
                {!onlyPics(it.row) && it.row.pics.length > 0 && <Pictures pics={it.row.pics} mine={it.row.m.sender_id === YOU} />}
                {it.row.diag && <small className="sup-note sup-sent">Diagnostics attached</small>}
              </>
            )
          }
        />
      ) : (
        <div className="chat-body">
          <div className="starters">
            {own && (
              <p className="sup-note">
                Welcome. Help with setup and configuration is free, on your own server too. Nothing you write here goes out until you send it.
              </p>
            )}
            <ul>
              {[...STARTERS, own ? SETUP : BILL].map((s) => (
                <li key={s}>
                  <button className="starter" type="button" onClick={() => setFill({ text: s })}>
                    <span>{s}</span>
                    <Icon name="arrow" />
                  </button>
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}
      <footer className="chat-foot" data-dock>
        {refresh.data?.failed || refresh.isError ? (
          <p className="sup-note" role="status">
            Could not check for replies just now.
          </p>
        ) : waiting && !error ? (
          <p className="sup-note" role="status">
            Sent to Tico support. Replies usually take under 10 minutes and show up here
            {email ? ' and by email' : ''}.
          </p>
        ) : null}
        {attached && (
          <div className="sup-attached">
            <Icon name="file" />
            <span>Diagnostics</span>
            <button type="button" className="lnk" onClick={() => setReviewing(true)}>
              Review
            </button>
            <IconButton icon="close" label="Remove diagnostics" size="sm" quiet onClick={() => setAttached(null)} />
          </div>
        )}
        {error && (
          <p className="sup-note sup-err" role="alert">
            {error}
          </p>
        )}
        {refused && (
          <p className="sup-note" role="status">
            {IMAGES_NOTE}
          </p>
        )}
        <Composer
          id={SUPPORT_CHAT}
          // images only (queries.ts takeImages); anything else stays out with the note above
          accept={IMAGE_TYPES.join(',')}
          takeFiles={takeFiles}
          me={me?.id ?? YOU}
          to={NAME}
          fill={fill}
          // Tico support reads it, not the teammates an @ would name
          mentions={false}
          onSend={(text, files) => (files.length ? send(text, files) : void send(text, files))}
        />
      </footer>
      <Diagnostics open={reviewing} onOpenChange={setReviewing} attached={attached} onAttach={setAttached} />
      <Dialog
        open={asking}
        onOpenChange={setAsking}
        alert
        title="Delete chat history?"
        description="Every message and its diagnostics, here and at Tico support."
        actions={
          <>
            <Button onClick={() => setAsking(false)}>Cancel</Button>
            <Button
              variant="primary"
              onClick={async () => {
                setAsking(false);
                const r = await press('support.deleteHistory');
                if (!r.ok) setError(reasonIn(r) ?? 'Could not delete. Try again.');
              }}
            >
              Delete
            </Button>
          </>
        }
      />
    </>
  );
}
