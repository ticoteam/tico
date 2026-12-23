import { createContext, use, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type DragEvent, type KeyboardEvent, type MouseEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { directoryQuery, type Actor } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { IconButton } from '@/kit/IconButton';
import { Icon } from '@/kit/Icon';
import { MenuItemBody } from '@/kit/Menu';
import { PictureViewer, type Picture } from '@/kit/PictureViewer';
import { useCards } from '@/kit/Popover';
import { setOfflineSlot } from '@/kit/OfflineBar';
import { toast } from '@/kit/Toast';
import { Viewer } from '@/kit/Viewer';
import { fitText } from '@/lib/fitText';
import { isComposing } from '@/lib/keyboard';
import { readPref, removePref, writePref } from '@/prefs';
import { mentionAt, mentionMatches, mentionText } from './mentions';

/** A switcher can keep files for the lifetime of its sheet. Never persist them to storage. */
export const AttachmentDrafts = createContext<Map<string, File[]> | null>(null);

const DRAFT_KEEP_MS = 30 * 86_400_000;
const PASTE_ATTACH_BYTES = 32 * 1024;

interface Draft {
  text: string;
  at: number;
}

/** A draft per person and conversation (architecture.md 4, drafts): `tico-next:draft.v1:<person>:<conversation>`. */
const draftKey = (who: string, id: string) => `draft.v1:${who}:${id}`;

// Typed words wait here a moment before they are stored: each store is a synchronous localStorage write and wakes
// every preference's readers, once per key press. A read sees them at once; they are stored when typing pauses, and at
// once on a send or a clear, when the box goes, and when the page hides or leaves.
const DRAFT_SETTLE_MS = 300;
const typed = new Map<string, string>();
let settle: ReturnType<typeof setTimeout> | undefined;

const storeDraft = (key: string, text: string) => writePref<Draft | null>(key, text ? { text, at: Date.now() } : null);

/* The words of messages that were not sent (queries.ts), by the box they were written in: a page loaded again puts them
   back in that box, before what was typed there since. Never their files. */
const unsentKey = (who: string) => `unsent.v1:${who}`;
const readUnsent = (who: string) => readPref<Record<string, Draft>>(unsentKey(who), {});
const broughtBack = new Set<string>();

function bringBack(who: string): void {
  if (broughtBack.has(who)) return;
  broughtBack.add(who);
  const left = Object.entries(readUnsent(who));
  if (!left.length) return;
  removePref(unsentKey(who));
  for (const [box, d] of left)
    if (Date.now() - d.at < DRAFT_KEEP_MS) writeDraft(who, box, [d.text, readDraft(who, box)].filter((t) => t.trim()).join('\n\n'));
}

/** What the messages of a box not sent say, kept until they are sent (''). */
export function keepUnsentWords(who: string, box: string, text: string): void {
  bringBack(who);
  const { [box]: was, ...rest } = readUnsent(who);
  if (text) writePref(unsentKey(who), { ...rest, [box]: { text, at: Date.now() } });
  else if (was && Object.keys(rest).length) writePref(unsentKey(who), rest);
  else if (was) removePref(unsentKey(who));
}

export function readDraft(who: string, id: string): string {
  bringBack(who);
  const waiting = typed.get(draftKey(who, id));
  if (waiting !== undefined) return waiting;
  const d = readPref<Draft | null>(draftKey(who, id), null);
  return d && typeof d.text === 'string' && Date.now() - d.at < DRAFT_KEEP_MS ? d.text : '';
}

/** Store a draft now (a clear, a failed send's words put back). */
export function writeDraft(who: string, id: string, text: string): void {
  const key = draftKey(who, id);
  typed.delete(key);
  storeDraft(key, text);
}

/** Store a draft once typing pauses; readDraft answers it meanwhile. */
export function typeDraft(who: string, id: string, text: string): void {
  typed.set(draftKey(who, id), text);
  clearTimeout(settle);
  settle = setTimeout(flushDrafts, DRAFT_SETTLE_MS);
}

/** Store every draft still waiting. */
export function flushDrafts(): void {
  clearTimeout(settle);
  settle = undefined;
  const waiting = [...typed];
  typed.clear();
  for (const [key, text] of waiting) storeDraft(key, text);
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', flushDrafts);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushDrafts();
  });
}

/** The server's caps on a message's files (backend/media.py): 25, each at most 50 MB. */
export const MAX_FILES = 25;
export const MAX_FILE_BYTES = 50_000_000;
/** All of a message's files: under the 100 MB a multipart upload request may be (backend/media.py), less room for the form's
    own bytes (its text, page and part headers). */
export const MAX_SEND_BYTES = 99_000_000;

/** `adding` after `current`, past the caps: what a cap leaves out is said once per cap, never dropped quietly. */
export function withFiles(current: readonly File[], adding: readonly File[]): File[] {
  const next = [...current];
  let total = next.reduce((n, f) => n + f.size, 0);
  const over = new Set<string>();
  for (const f of adding) {
    if (f.size > MAX_FILE_BYTES) over.add('Files up to 50 MB');
    else if (next.length >= MAX_FILES) over.add('Up to 25 files');
    else if (total + f.size > MAX_SEND_BYTES) over.add('Up to 99 MB a message');
    else {
      next.push(f);
      total += f.size;
    }
  }
  for (const text of over) toast({ text, kind: 'failed' });
  return next;
}

/** Files the browser draws in the tray: pictures as themselves, a video by its first frame. */
const PICTURE = /^image\/(png|jpeg|gif|webp|avif|bmp|svg\+xml)$/;
const VIDEO = /^video\/(mp4|webm|quicktime|ogg)$/;

/** A tray picture from an object URL that lives as long as its element: freed on remove, on send and on unmount. */
function Thumb({ file }: { file: File }) {
  const video = VIDEO.test(file.type);
  const show = useCallback(
    (el: HTMLImageElement | HTMLVideoElement | null) => {
      if (!el) return;
      const url = URL.createObjectURL(file);
      // iPhone Safari draws no frame of a video until it is told a moment to show
      el.src = video ? `${url}#t=0.1` : url;
      return () => URL.revokeObjectURL(url);
    },
    [file, video],
  );
  return video ? <video ref={show} muted playsInline preload="metadata" aria-hidden="true" /> : <img ref={show} alt="" />;
}

/** A tray file open large: its pictures walked in the picture viewer, or one video. */
interface TrayView {
  open: boolean;
  urls: string[];
  pictures: Picture[];
  at: number;
  video?: { src: string; name: string };
}

/** Whether a drag carries files (a dragged link or text is the browser's). */
const carriesFiles = (e: DragEvent) => e.dataTransfer.types.includes('Files');

export interface ComposerProps {
  /** The conversation: its draft is kept under this id. */
  id: string;
  /** The signed-in person (the draft's owner). */
  me: string;
  /** Who it goes to: "Message Tico". */
  to: string;
  /** An optimistic send returns nothing. A send without a pending row resolves to whether it accepted the draft. */
  onSend: (text: string, files: File[]) => void | Promise<boolean>;
  /** Words to put in the box (a failed message taken back, a starter); a new object each time. `blank`: only into an
      empty box, never over words typed there. `focus`: false to update without moving focus. */
  fill?: { text: string; blank?: boolean; focus?: boolean } | null;
  /** The box's words in place of "Message <to>" ("Reply to Sam Lee"). */
  label?: string;
  /** false: no files (a mail reply attaches none). */
  attach?: boolean;
  /** Only these files (the picker's `accept`): a long paste stays words, never a text file. */
  accept?: string;
  /** What joins the tray of what is added (default `withFiles`, the server's caps); it says what it leaves out. */
  takeFiles?: (current: readonly File[], adding: readonly File[]) => File[];
  /** Files alone do not send: the box needs words too. */
  needsText?: boolean;
  /** false: the chat has not loaded enough to keep a pending message. */
  canSend?: boolean;
  /** false: no names after @ (a box whose words reach no teammate). */
  mentions?: boolean;
  /** Actor ids the @ list shows ahead of everyone else (a task's people and agents). */
  mentionFirst?: readonly string[];
  /** The only actor ids the @ list may name (a direct chat's members: the server refuses an @ of anyone outside). */
  mentionOnly?: readonly string[];
  /** Whom it writes to, a chip at the start of the box (a task's Comments: "↩ QA: Which DSN should…", "@ro"); ×
      takes it away (`onDrop`). `at`: an @ token. */
  chip?: { text: string; at?: boolean; onDrop: () => void } | null;
  /** Whom it writes to is still being read: no words in the empty box, which the chip would push along. */
  waits?: boolean;
  /** Told the box's words as they are typed, and nothing once they are sent. */
  onText?: (text: string) => void;
  /** Out of sight for now, its words and files kept (another box is open over it). */
  hidden?: boolean;
}

const NOBODY: readonly string[] = [];
const allActors = (d: { actors: Actor[] }) => d.actors;

/** Where you type. Enter sends, Shift+Enter breaks the line; the draft survives a reload. An @ opens the names of the
    people and agents the viewer may see: arrows move, Enter or Tab picks, Escape closes. */
export function Composer({ id, me, to, onSend, fill, label: own, attach = true, accept, takeFiles = withFiles, needsText = false, canSend = true, mentions = true, mentionFirst = NOBODY, mentionOnly, chip, waits = false, onText, hidden = false }: ComposerProps) {
  const cards = useCards();
  const [text, setText] = useState(() => {
    const saved = readDraft(me, id);
    return fill && (!fill.blank || !saved.trim()) ? fill.text : saved;
  });
  const attachments = use(AttachmentDrafts);
  const key = draftKey(me, id);
  const [files, setFiles] = useState<File[]>(() => attachments?.get(key) ?? []);
  useLayoutEffect(() => {
    if (!attachments) return;
    if (files.length) attachments.set(key, files);
    else attachments.delete(key);
  }, [attachments, key, files]);
  const convKey = `${me}:${id}`;
  const [sendingKeys, setSendingKeys] = useState<ReadonlySet<string>>(() => new Set());
  const sending = sendingKeys.has(convKey);
  const activeConvRef = useRef(convKey);
  useLayoutEffect(() => {
    activeConvRef.current = convKey;
  }, [convKey]);
  const box = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => fitText(box.current), [text]);
  const inlinePaste = useRef(false);
  // The app's one offline bar stands right above the box while it is typed in (kit/OfflineBar): this box names its slot
  // when it takes the focus and clears it when it loses it, or goes.
  const offSlot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const slot = offSlot.current;
    // focused already (focus kept across Strict Mode's second setup, or an autofocus): this box holds the slot
    if (slot && box.current && document.activeElement === box.current) setOfflineSlot('typing', slot);
    return () => setOfflineSlot('typing', null, slot);
  }, []);
  // the box going stores what it was typing
  useEffect(() => flushDrafts, []);
  const picker = useRef<HTMLInputElement>(null);
  const [shownFor, setShownFor] = useState(`${me}:${id}`);
  const [filled, setFilled] = useState(fill);
  const [caret, setCaret] = useState<number | null>(null);
  // The person moved into the box themselves (a press, Tab, or typing), not Tico putting the cursor there (Cmd+J, the
  // phone's Tico button): the suggestions over the box step away until they leave it (`data-in`, Menu.css, support.css).
  const [entered, setEntered] = useState(false);
  // The @ whose list was closed (Escape, a pick): it stays closed until another @ is typed.
  const [shut, setShut] = useState<number | null>(null);
  const [active, setActive] = useState(0);
  const placeAt = useRef<number | null>(null);
  const listId = useId();

  const at = mentions && caret !== null ? mentionAt(text, caret) : null;
  const asking = at !== null && at.start !== shut;
  // Read only once an @ is typed; the shell has usually read the directory already.
  const everyone = useQuery({ ...directoryQuery, select: allActors, enabled: asking }).data;
  const names = asking && everyone ? mentionMatches(everyone, at.query, me, mentionFirst, mentionOnly) : [];
  const open = names.length > 0;
  const current = Math.min(active, names.length - 1);

  useLayoutEffect(() => {
    if (placeAt.current === null || !box.current) return;
    box.current.setSelectionRange(placeAt.current, placeAt.current);
    placeAt.current = null;
  });

  // Words put in the box: it takes the focus, the caret after them (unless the caller asked not to move focus).
  useLayoutEffect(() => {
    if (!filled || !box.current || filled.focus === false) return;
    const end = box.current.value.length;
    box.current.focus();
    box.current.setSelectionRange(end, end);
  }, [filled]);

  // The row under the arrow keys stays in view when the list scrolls (a phone's rows are taller).
  useLayoutEffect(() => {
    if (open) document.getElementById(`${listId}-${current}`)?.scrollIntoView?.({ block: 'nearest' });
  }, [open, current, listId]);

  // New words in the box (another conversation's draft, words put back): no @ list until the caret is placed again.
  const forget = () => {
    setCaret(null);
    setShut(null);
    setActive(0);
  };
  // the tray's picture or video opened large, from object URLs of its own: freed when it is replaced, when its files
  // leave the tray (a remove, a send) and when the box goes
  const [view, setView] = useState<TrayView | null>(null);
  const viewUrls = view?.urls;
  useEffect(() => (viewUrls ? () => viewUrls.forEach((u) => URL.revokeObjectURL(u)) : undefined), [viewUrls]);
  const openLarge = (f: File) => {
    if (VIDEO.test(f.type)) {
      const src = URL.createObjectURL(f);
      setView({ open: true, urls: [src], pictures: [], at: 0, video: { src, name: f.name } });
      return;
    }
    const shown = files.filter((g) => PICTURE.test(g.type));
    const pictures = shown.map((g) => ({ src: URL.createObjectURL(g), name: g.name }));
    setView({ open: true, urls: pictures.map((p) => p.src), pictures, at: shown.indexOf(f) });
  };
  const add = (adding: readonly File[]) => {
    // nothing joins a send already on its way: it would be cleared when that send lands
    if (!attach || sending || !adding.length) return false;
    const next = takeFiles(files, adding);
    if (next.length === files.length) return false;
    setFiles(next);
    return true;
  };
  // Another conversation in the same box: its own draft.
  const switched = shownFor !== `${me}:${id}`;
  const baseText = switched ? readDraft(me, id) : text;
  if (switched) {
    setShownFor(`${me}:${id}`);
    setText(baseText);
    setFiles(attachments?.get(key) ?? []);
    setView(null);
    forget();
  }
  if (fill !== filled) {
    setFilled(fill);
    if (fill) {
      if (!fill.blank || !baseText.trim()) {
        setText(fill.text);
        if (!fill.blank) writeDraft(me, id, fill.text);
        forget();
      }
    }
  }

  const ready = canSend && (text.trim().length > 0 || (files.length > 0 && !needsText));

  const send = () => {
    if (!ready || sending) return;
    // the words as sent are stored before anything else, so a send the page leaves during keeps them
    flushDrafts();
    const clear = () => {
      setText('');
      setFiles([]);
      setView(null);
      forget();
      onText?.('');
    };
    const accepted = onSend(text.trim(), files);
    if (!accepted) {
      clear();
      writeDraft(me, id, '');
      box.current?.focus();
      return;
    }
    const sentKey = convKey;
    const sentMe = me;
    const sentId = id;
    const sentText = text;
    setSendingKeys((prev) => new Set(prev).add(sentKey));
    const finish = () => {
      setSendingKeys((prev) => {
        if (!prev.has(sentKey)) return prev;
        const next = new Set(prev);
        next.delete(sentKey);
        return next;
      });
    };
    void accepted.then(
      (ok) => {
        if (ok) {
          if (readDraft(sentMe, sentId) === sentText) writeDraft(sentMe, sentId, '');
          if (activeConvRef.current === sentKey) clear();
        }
        finish();
      },
      () => finish(),
    );
  };

  const type = (next: string, at: number | null) => {
    setText(next);
    onText?.(next);
    setEntered(true);
    typeDraft(me, id, next);
    setCaret(at);
    setActive(0);
    if (shut !== null && (at === null || mentionAt(next, at)?.start !== shut)) setShut(null);
  };

  const pick = (who: Actor) => {
    if (!at || caret === null) return;
    // The whole @word goes, through a selection and the rest of the word after it (a name's letters, dots and dashes,
    // never into the next @); one space follows the name.
    const from = Math.max(caret, box.current?.selectionEnd ?? caret);
    const after = text.slice(from);
    let word = /^[\w.-]*/.exec(after)![0];
    // a full stop or dash that ends the sentence is not part of the name
    if (!after.slice(word.length) || /^\s/.test(after.slice(word.length))) word = word.replace(/[.-]+$/, '');
    const rest = after.slice(word.length);
    // no space before punctuation or a space already there; the caret goes past that space
    const put = /^[\s,;:!?.)\]}'"]/.test(rest) ? mentionText(who) : `${mentionText(who)} `;
    const next = text.slice(0, at.start) + put + rest;
    const end = at.start + put.length + (/^\s/.test(rest) ? 1 : 0);
    type(next, end);
    setShut(at.start);
    placeAt.current = end;
    box.current?.focus();
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // ClipboardEvent has no modifier keys. The shortcut's keydown comes before paste.
    inlinePaste.current = e.shiftKey && (e.metaKey || e.ctrlKey) && (e.code === 'KeyV' || e.key.toLowerCase() === 'v');
    if (open && !isComposing(e)) {
      const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0;
      if (step) {
        e.preventDefault();
        setActive((current + step + names.length) % names.length);
        return;
      }
      if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') {
        e.preventDefault();
        pick(names[current]!);
        return;
      }
      if (e.key === 'Escape') {
        // Closes the list, not the sheet or dialog the box sits in.
        e.preventDefault();
        e.stopPropagation();
        setShut(at!.start);
        return;
      }
    }
    if (e.key !== 'Enter' || e.shiftKey || isComposing(e)) return;
    e.preventDefault();
    send();
  };

  const label = own ?? `Message ${to}`;
  // a phone's box says just "Message", so a long name never clips behind the paperclip; it is still read out in full
  const hint = own ?? (cards ? 'Message' : label);
  return (
    // The tray and the box take a drop together; a reply box inside a chat takes its own. `display: contents`: the two
    // lay out as they did without it.
    <div
      className="composer-drop"
      hidden={hidden || undefined}
      onDragOver={attach ? (e) => carriesFiles(e) && e.preventDefault() : undefined}
      onDrop={
        attach
          ? (e) => {
              if (!carriesFiles(e)) return;
              e.preventDefault();
              e.stopPropagation();
              add([...e.dataTransfer.files]);
            }
          : undefined
      }
    >
      <div className="offbar-slot" ref={offSlot} />
      {files.length > 0 && (
        <div className="composer-tray">
          {files.map((f, i) => {
            const thumb = PICTURE.test(f.type) || VIDEO.test(f.type);
            // The box keeps the focus (and a phone its keyboard) while a tray button is pressed: its blur would move
            // the bar under the finger, and the tap would land beside the button.
            const keep = (e: MouseEvent) => e.preventDefault();
            const x = (
              <button type="button" className="composer-x" aria-label={`Remove ${f.name}`} title={`Remove ${f.name}`} disabled={sending} onMouseDown={keep}
                onClick={() => {
                  setView(null);
                  setFiles(files.filter((_, j) => j !== i));
                }}>
                <Icon name="close" />
              </button>
            );
            // a file picked and not sent: a reload would lose it (features/notices/recovery.ts), unlike the words
            return thumb ? (
              <span key={`${f.name}:${i}`} className="composer-thumb" data-unsent="">
                <button type="button" className="composer-open" aria-label={`Open ${f.name}`} title={f.name} disabled={sending} onMouseDown={keep} onClick={() => openLarge(f)}>
                  <Thumb file={f} />
                </button>
                {x}
              </span>
            ) : (
              <span key={`${f.name}:${i}`} className="file composer-file" data-unsent="">
                <Icon name="file" />
                <span>{f.name}</span>
                {x}
              </span>
            );
          })}
        </div>
      )}
      {view?.video ? (
        <Viewer open={view.open} onClose={() => setView({ ...view, open: false })} title={view.video.name} look="bare">
          {view.open && <video className="composer-video" src={view.video.src} controls autoPlay playsInline aria-label={view.video.name} />}
        </Viewer>
      ) : view ? (
        <PictureViewer local pictures={view.pictures} at={view.open ? view.at : null} onAtChange={(at) => setView(at == null ? { ...view, open: false } : { ...view, at })} />
      ) : null}
      <div className={text ? 'composer is-typing' : 'composer'} data-in={entered || undefined}>
        {chip && (
          <span className={chip.at ? 'composer-aim is-at' : 'composer-aim'}>
            <span className="composer-aim-text">{chip.text}</span>
            <button type="button" className="composer-aim-x" aria-label={`Remove ${chip.text}`} title={`Remove ${chip.text}`} onClick={() => {
              chip.onDrop();
              box.current?.focus();
            }}>
              <Icon name="close" />
            </button>
          </span>
        )}
        <textarea
          ref={box}
          className="composer-text"
          rows={1}
          aria-label={label}
          placeholder={waits ? undefined : hint}
          value={text}
          readOnly={sending}
          onChange={(e) => type(e.target.value, e.target.selectionStart)}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart)}
          onFocus={() => setOfflineSlot('typing', offSlot.current)}
          onBlur={() => {
            inlinePaste.current = false;
            setCaret(null);
            setEntered(false);
            setOfflineSlot('typing', null, offSlot.current);
          }}
          onPointerDown={() => setEntered(true)}
          // Tab's key comes up in the box it moved to; Cmd+J's and the Tico button's focus brings no Tab
          onKeyUp={(e) => {
            if (e.key === 'Tab') setEntered(true);
            if (e.key === 'Shift' || e.code === 'KeyV' || e.key.toLowerCase() === 'v') inlinePaste.current = false;
          }}
          onKeyDown={onKey}
          onPaste={
            attach
              ? (e) => {
                  const inline = inlinePaste.current;
                  inlinePaste.current = false;
                  const plain = e.clipboardData.getData?.('text/plain');
                  // Some sources, such as spreadsheets, carry a picture of the same text.
                  if (plain) {
                    if (inline || sending || accept) return;
                    const content = new Blob([plain]);
                    if (content.size < PASTE_ATTACH_BYTES) return;
                    const names = new Set(files.map((file) => file.name));
                    let name = 'pasted-text.txt';
                    for (let n = 2; names.has(name); n++) name = `pasted-text-${n}.txt`;
                    if (add([new File([content], name, { type: 'text/plain' })])) e.preventDefault();
                  } else {
                    const pasted = [...e.clipboardData.files];
                    if (!pasted.length) return;
                    e.preventDefault();
                    add(pasted);
                  }
                }
              : undefined
          }
          // A combobox while its names are open (as @github/combobox-nav does), a plain text box otherwise.
          role={open ? 'combobox' : undefined}
          aria-autocomplete={mentions ? 'list' : undefined}
          aria-haspopup={open ? 'listbox' : undefined}
          aria-controls={open ? listId : undefined}
          aria-expanded={open ? true : undefined}
          aria-activedescendant={open ? `${listId}-${current}` : undefined}
        />
        {open && (
          <div id={listId} className="menu mention-pop" role="listbox" aria-label="Mention">
            {names.map((a, i) => (
              <a
                key={a.id}
                id={`${listId}-${i}`}
                role="option"
                aria-selected={i === current}
                data-highlighted={i === current ? '' : undefined}
                // The box keeps the focus (and a phone its keyboard) while a name is tapped.
                onMouseDown={(e) => e.preventDefault()}
                onMouseEnter={() => setActive(i)}
                onClick={() => pick(a)}
              >
                <MenuItemBody label={a.name} lead={<Avatar kind={a.kind} name={a.name} hue={a.hue} size={22} decorative />} />
              </a>
            ))}
          </div>
        )}
        {attach && (
          <>
            <input
              ref={picker}
              type="file"
              multiple
              accept={accept}
              tabIndex={-1}
              aria-hidden="true"
              onChange={(e) => {
                const picked = [...(e.target.files ?? [])];
                e.target.value = '';
                add(picked);
              }}
            />
            <IconButton icon="attach" label="Attach a file" size="sm" disabled={sending} onClick={() => picker.current?.click()} />
          </>
        )}
        <button className={ready ? 'send is-ready' : 'send'} type="button" aria-label="Send" disabled={!ready || sending} onClick={send}>
          <Icon name="send" />
        </button>
      </div>
    </div>
  );
}
