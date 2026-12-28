import { useInfiniteQuery, useQueries, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { defaultStringifySearch } from '@tanstack/react-router';
import { useEffect, useState } from 'react';
import { ApiError } from '@/api/client';
import { ChatFault, clock, dayKey, dayLabel, MessageBones, useToday } from '@/conversation';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Count } from '@/kit/Count';
import { Empty } from '@/kit/Empty';
import { SettledSearch } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Markdown } from '@/kit/Markdown';
import { Menu, MenuItem } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { Row } from '@/kit/Row';
import { VirtualList } from '@/kit/VirtualList';
import { fmtStamp } from '@/lib';
import { faultHides, faultReason, ItemHead, type ItemHeadProps, ListAndItem, PageMore, ReadFault } from '@/pagekinds';
import { contactsOf, letterAt, letterRows, letterUnread, senderName, type Letter, type LetterRow, type Text } from './model';
import { ChatWith, press } from './people';
import { keepInboxFirstPage, letterQuery, mailboxesQuery, mailFindQuery, mailInstructionsQuery, textListQuery, textQuery, textsBySenderQuery, type Mailbox } from './queries';
import { AgentBox } from './AgentBox';
import './threads.css';

const DRAFT = 'DRAFT';

export interface MailPageProps {
  /** The mailbox read; the first one when left out. */
  box?: string;
  /** The open mail thread's id. */
  open?: string;
  /** The mailbox agent's instructions open instead of a mail. */
  view?: 'instructions';
  /** The words searched for (`?q=`). */
  q?: string;
}

/** Mail: the company's mailboxes, a row per conversation, the open one in full with a reply box. */
export function MailPage({ box, open, view, q: words }: MailPageProps) {
  const boxes = useSuspenseQuery(mailboxesQuery).data;
  const selected = boxes.find((b) => b.address === box);
  const mailbox = selected ?? boxes[0];
  const current = mailbox?.address ?? '';
  const available = box === undefined || !!selected;
  const agent = !!mailbox?.agent_instructions;
  const reading = available && view === 'instructions' && agent;
  const narrowed = !!words;
  // Nothing can read a mailbox until someone connects Google for it: ask for nothing, show the way there.
  const cut = mailbox?.connection === 'none';
  const list = useInfiniteQuery(mailFindQuery(cut ? '' : current, words));
  // the inbox left holds its first page alone: the menu's Threads list keeps that one read, not every page read here
  const inbox = cut ? '' : current;
  useEffect(() => (inbox ? () => keepInboxFirstPage(inbox) : undefined), [inbox]);
  const rows = letterRows(list.data?.pages.flatMap((p) => p.messages) ?? []);
  // An opened mail keeps the words it was found by.
  const keep: Record<string, string> = words ? { q: words } : {};
  const back = { to: '/threads/mail', label: 'Mail', search: { box: current, q: words } };
  // With more than one mailbox an empty one stays a list: the filter in the head leads to the others.
  const pick = boxes.length > 1;
  const none = boxes.length === 0;
  const unconnected = cut || (list.error instanceof ApiError && list.error.code === 'not_connected');
  const letterId = available && mailbox && !unconnected ? open : undefined;
  const state =
    none || unconnected
      ? 'empty'
      : current && list.isPending
        ? 'loading'
        : faultHides(list)
          ? 'fault'
          : rows.length === 0 && !letterId && !agent && !pick && !narrowed
            ? 'empty'
            : 'ready';
  // Reaching the end reads the next page: never while a read is on its way (a refresh clears the failed page's mark
  // while it runs, and the next page would cancel it), and never after one failed: Load more reads that again.
  const more = () => {
    if (list.hasNextPage && !list.isFetching && !list.isFetchNextPageError) void list.fetchNextPage();
  };
  return (
    <ListAndItem
      title="Mail"
      path="/threads/mail"
      className="is-mail"
      actions={
        <>
          {pick && (
            <Menu trigger={<IconButton icon="filter" label="Mailbox" data-phone />}>
              {boxes.map((b) => (
                <MenuItem key={b.address} label={b.name || b.address} on={b.address === current} onSelect={() => void press('mail.pickBox', { box: b.address })} />
              ))}
            </Menu>
          )}
        </>
      }
      search={<SettledSearch label="Find mail" placeholder="Find mail" value={words ?? ''} onSettle={(next) => void press('mail.find', { box: selected?.address, q: next || undefined })} wide />}
      listLabel="Mail"
      list={
        <>
          {agent && (
            <Row
              className="tl-row tl-catch"
              title="Instructions"
              href={`/threads/mail${defaultStringifySearch({ box: current, ...keep, view: 'instructions' })}`}
              selected={!!reading}
              target="page:/threads/mail?view=instructions"
            >
              <span className="tl-kind">
                <Icon name="rules" />
              </span>
              <span className="row-title">Instructions</span>
              <span />
              <span className="tl-slot" />
            </Row>
          )}
          {rows.length === 0 && narrowed && <Empty icon="search" title="No matches" />}
          {pick && rows.length === 0 && !agent && !narrowed && <Empty title="No mail" />}
          <VirtualList
            className="tl-vl"
            label="Mail"
            items={rows}
            getKey={(r) => r.letter.thread_id}
            estimateSize={55}
            measure
            onReachEnd={more}
            renderItem={(r) => <MailRow r={r} box={current} keep={keep} selected={!reading && r.letter.thread_id === letterId} />}
          />
          {list.isFetchNextPageError && <OlderAgain what="Older mail" list={list} />}
        </>
      }
      open={!!letterId || !!reading}
      state={state}
      empty={
        none || unconnected
          ? {
              title: unconnected ? 'Mail is not connected' : 'No mail yet',
              action: <Button onClick={() => press('tools.open', { tool: 'mailbox' })}>Connect mail</Button>,
            }
          : { title: 'No mail' }
      }
      reads={[list]}
      {...(reading
        ? {
            itemHead: <ItemHead title="Instructions" target="page:/threads/mail?view=instructions" back={back} />,
            item: <Instructions box={current} />,
            itemLabel: 'Instructions',
          }
        : letterId && mailbox
          ? {
              itemHead: <LetterHead box={mailbox} id={letterId} back={back} />,
              item: <LetterBody box={current} id={letterId} />,
              // the box talks only to the mailbox's agent, never to whoever wrote (the agent drafts any reply)
              foot: typeof mailbox.agent_bot === 'string' && <MailAgentBox box={current} id={letterId} agent={mailbox.agent_bot} />,
              itemLabel: 'Mail',
            }
          : {})}
    />
  );
}


/** An address too long for its row breaks after its @, not inside a word. */
function breakAt(from: string) {
  const at = from.indexOf('@') + 1;
  if (!at) return from;
  return (
    <>
      {from.slice(0, at)}
      <wbr />
      {from.slice(at)}
    </>
  );
}

function MailRow({ r, box, keep, selected }: { r: LetterRow; box: string; keep: Record<string, string>; selected: boolean }) {
  const l = r.letter;
  const from = senderName(l);
  const subject = l.subject || '(no subject)';
  const at = letterAt(l);
  return (
    <Row
      className="ml-row"
      title={`${from}: ${subject}`}
      href={`/threads/mail${defaultStringifySearch({ box, ...keep, open: l.thread_id })}`}
      selected={selected}
      unread={letterUnread(l)}
      target={`letter:${l.thread_id}`}
    >
      <Avatar kind="person" name={from} className="is-out" decorative />
      <span className="ml-main">
        <span className="ml-from">{breakAt(from)}</span>
        {r.count > 1 && <Count n={r.count} label={`${r.count} letters`} />}
        <span className="ml-sub">{subject}</span>
        {l.has_attachment && <Icon name="attach" label="Attachment" />}
      </span>
      {at ? <Ago at={at} className="row-age" /> : <span />}
    </Row>
  );
}

/** The open mail's head: who wrote first and their address, the mailbox's agent, Archive and ⋯. */
function LetterHead({ box, id, back }: { box: Mailbox; id: string; back: ItemHeadProps['back'] }) {
  const { data } = useQuery(letterQuery(box.address, id));
  const first = data?.find((l) => !l.labels?.includes(DRAFT));
  const last = data?.at(-1);
  const from = first ? senderName(first) : 'Mail';
  const organize = box.may?.organize !== false;
  return (
    <ItemHead
      title={from}
      target={`letter:${id}`}
      back={back}
      lead={first ? <Avatar kind="person" name={from} className="is-out" size={28} /> : undefined}
      actions={
        <>
          {first?.from_addr && first.from_addr !== from && <span className="lt-addr">{first.from_addr}</span>}
          {typeof box.agent_bot === 'string' && <ChatWith actor={`bot:${box.agent_bot}`} />}
          {organize && data && (
            <IconButton icon="archive" label="Archive" onClick={() => press('mail.archive', { box: box.address, letter: id, ids: data.map((l) => l.msg_id) })} />
          )}
        </>
      }
      more={
        organize && last ? (
          <PageMore>
            <MenuItem label="Mark unread" icon="updates" onSelect={() => void press('mail.markUnread', { box: box.address, letter: last.msg_id })} />
          </PageMore>
        ) : undefined
      }
    />
  );
}

function LetterBody({ box, id }: { box: string; id: string }) {
  const { data, isPending, isError, error, refetch } = useQuery(letterQuery(box, id));
  if (isPending) return <MessageBones label="Loading mail" className="lt-bones" />;
  if (isError)
    return <ChatFault what="This mail" read={{ error, refetch }} />;
  return (
    <>
      <div className="lt-top">
        <h3 className="lt-subject">
          {data[0]?.subject || '(no subject)'}
          {data.length > 1 && <Count n={data.length} label={`${data.length} letters`} />}
        </h3>
      </div>
      {data.map((l) => (
        <LetterPart key={l.msg_id} l={l} />
      ))}
    </>
  );
}

/** Under an open mail: a box to the mailbox's agent about this mail. */
function MailAgentBox({ box, id, agent }: { box: string; id: string; agent: string }) {
  // the mail by its own thread id (the mailbox's agent reads its mail by it); the draft by the mail's whole address
  return (
    <AgentBox
      agent={`bot:${agent}`}
      from={{ page: 'mail', label: 'Mail', item: { kind: 'mail', id } }}
      draftId={`agent:/threads/mail${defaultStringifySearch({ box, open: id })}`}
    />
  );
}

/** What the mailbox's agent works from; written in the agent's own files, so read only here. */
function Instructions({ box }: { box: string }) {
  const { data, isPending, isError, error, refetch } = useQuery(mailInstructionsQuery(box));
  if (isPending) return <MessageBones label="Loading instructions" className="lt-bones" />;
  if (isError)
    return (
      <ReadFault what="The instructions" reads={[{ error, refetch }]} />
    );
  if (!data.instructions.trim()) return <Empty icon="rules" title="No instructions" />;
  return (
    <article className="lt read">
      <Markdown text={data.instructions} />
    </article>
  );
}

const size = (n: number) => (n >= 1_048_576 ? `${(n / 1_048_576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

function LetterPart({ l }: { l: Letter }) {
  const from = senderName(l);
  const draft = l.labels?.includes(DRAFT);
  const at = letterAt(l);
  return (
    <article className={draft ? 'lt is-draft' : 'lt'}>
      <div className="msg-meta">
        <Avatar kind="person" name={from} className="is-out" size={16} decorative />
        <b>{from}</b>
        {!!l.to?.length && (
          <span className="lt-to" title={l.to.join(', ')}>
            to {l.to.join(', ')}
          </span>
        )}
        {draft ? <Pill>Draft</Pill> : at && <time dateTime={at.toISOString()}>{fmtStamp(at)}</time>}
      </div>
      <div className="lt-body">{l.body ?? l.snippet}</div>
      {l.attachments?.map((f, i) => (
        <span key={`${f.name}:${i}`} className="file">
          <Icon name="file" />
          <span>{f.name}</span>
          {!!f.size && <em>{size(f.size)}</em>}
        </span>
      ))}
    </article>
  );
}

/* ---------------------------------------------------------------- Messaging */

export interface MessagingPageProps {
  /** The open contact: who the texts came from. */
  open?: string;
}

/** Messaging: one row per contact who texted the company's numbers, newest first; the open one as a chat. Read only:
    the server receives texts and sends none. */
export function MessagingPage({ open }: MessagingPageProps) {
  const [words, setWords] = useState('');
  const list = useInfiniteQuery(words ? textsBySenderQuery(words) : textListQuery);
  const find = words.toLowerCase();
  const messages = list.data?.pages.flatMap((p) => p.messages) ?? [];
  const contacts = contactsOf(find ? messages.filter((t) => (t.from ?? '').toLowerCase().includes(find)) : messages);
  // Reaching the end reads the next page: never while a read is on its way (a refresh clears the failed page's mark
  // while it runs, and the next page would cancel it), and never after one failed: Load more reads that again.
  const more = () => {
    if (list.hasNextPage && !list.isFetching && !list.isFetchNextPageError) void list.fetchNextPage();
  };
  return (
    <ListAndItem
      title="Messaging"
      path="/threads/messaging"
      search={<SettledSearch label="Find a conversation" placeholder="Find a conversation" value={words} onSettle={setWords} wide />}
      listLabel="Messaging"
      list={
        <>
          {contacts.length === 0 && words ? (
            <Empty icon="search" title="No matches" />
          ) : (
            <VirtualList
              className="tl-vl"
              label="Messaging"
              items={contacts}
              getKey={(t) => t.from ?? t.message_id}
              estimateSize={35}
              measure
              onReachEnd={more}
              renderItem={(t) => <ContactRow t={t} selected={t.from === open} />}
            />
          )}
          {list.isFetchNextPageError && <OlderAgain what="More contacts" list={list} />}
        </>
      }
      open={!!open}
      state={list.isPending ? 'loading' : faultHides(list) ? 'fault' : contacts.length === 0 && !open && !words ? 'empty' : 'ready'}
      empty={{ title: 'No texts yet' }}
      reads={[list]}
      {...(open
        ? {
            itemHead: (
              <ItemHead
                title={open}
                target={`contact:${open}`}
                back={{ to: '/threads/messaging', label: 'Messaging' }}
                lead={<Avatar kind="person" name={open} className="is-out" size={28} />}
              />
            ),
            item: <Texts from={open} />,
            itemLabel: open,
          }
        : {})}
    />
  );
}

/** Under a list whose next page failed: why it failed and a way to retry that page alone. */
function OlderAgain({ what, list }: { what: string; list: { error: unknown; fetchNextPage: () => Promise<unknown>; isFetchingNextPage: boolean } }) {
  return (
    <>
      <PageFailure what={what} error={list.error} />
      <Button onClick={() => list.fetchNextPage()} busy={list.isFetchingNextPage}>
        Load more
      </Button>
    </>
  );
}

function PageFailure({ what, error }: { what: string; error: unknown }) {
  return (
    <div className="tl-page-fault" role="status">
      {what} didn't load · {faultReason(error)}
    </div>
  );
}

function ContactRow({ t, selected }: { t: Text; selected: boolean }) {
  const from = t.from || 'Unknown';
  return (
    <Row className="tl-row is-contact" title={from} href={`/threads/messaging${defaultStringifySearch({ open: from })}`} selected={selected} target={`contact:${from}`}>
      <Avatar kind="person" name={from} className="is-out" decorative />
      <span className="row-title">{from}</span>
      <Ago at={t.received_at} className="row-age" />
    </Row>
  );
}

/** One contact's texts, oldest first, with a break at each day; each text in full. */
function Texts({ from }: { from: string }) {
  const today = useToday();
  const list = useInfiniteQuery(textsBySenderQuery(from));
  const texts = (list.data?.pages.flatMap((p) => p.messages.filter((t) => t.from === from)) ?? []).reverse();
  const full = useQueries({ queries: texts.map((t) => textQuery(t.message_id)) });
  if (list.isPending) return <MessageBones label="Loading texts" className="lt-bones" />;
  // an older page that failed and may pass keeps Older texts to press again; a refusal hides the texts (faultHides)
  if (faultHides(list)) return <ReadFault what="These texts" reads={[list]} />;
  return (
    <div className="mg-list">
      {list.isFetchNextPageError && <PageFailure what="Older texts" error={list.error} />}
      {list.hasNextPage && (
        <Button onClick={() => list.fetchNextPage()} busy={list.isFetchingNextPage}>
          Older texts
        </Button>
      )}
      {texts.map((t, i) => {
        const brk = i === 0 || dayKey(t.received_at) !== dayKey(texts[i - 1]?.received_at);
        return (
          <div key={t.message_id}>
            {brk && (
              <div className="day">
                <span>{dayLabel(t.received_at, today)}</span>
              </div>
            )}
            <div className="msg">
              <div className="msg-main">
                <div className="msg-meta">
                  <Avatar kind="person" name={from} className="is-out" size={16} decorative />
                  <b>{from}</b>
                  <time dateTime={t.received_at}>{clock(t.received_at)}</time>
                </div>
                <p className="lt-body">{full[i]?.data?.text ?? t.preview}</p>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}
