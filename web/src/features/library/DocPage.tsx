import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { refusal, run } from '@/actions';
import { meQuery } from '@/data';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { toast } from '@/kit/Toast';
import { Document, PageMore } from '@/pagekinds';
import { headings, Markdown } from '@/kit/Markdown';
import { Face, press, unTitled, when } from './parts';
import { docQuery, docVersionQuery, docVersionsQuery, externalDocAtQuery, externalDocQuery, type Doc } from './queries';
import type { DocSearch } from './search';
import './library.css';
import { useKeyboardHold } from '@/kit/KeyboardHold';
import { docDraftKey, dropDocDraft, readDocDraft, savedDocDraft, storeDocDrafts, typeDocDraft } from './docDraft';
import { pressedAt } from './pressedAt';

/* One doc (files.js docPage): its text at the reading measure, an outline beside it, the version in the head. There is
   no edit mode: the title renames in place, and pressing the text types in it where it was pressed; leaving it saves,
   and until a save is answered this browser keeps what was typed (docDraft.ts). `/library/new` is a new doc, and `/library/ext:<id>` a doc read from an outside source. */


export function DocPage({ doc, search }: { doc: string; search: DocSearch }) {
  if (doc === 'new') return <NewDoc />;
  if (doc.startsWith('ext:')) return <OutsideDoc id={doc.slice(4)} revision={search.revision} />;
  return <OneDoc id={doc} search={search} />;
}

/** Save a change against the version it started from, so a doc changed meanwhile is refused. */
async function keep(from: Doc, change: { title?: string; body?: string }, refused?: string): Promise<Doc | null> {
  const r = await run('docs.save', { doc: from.id, version: from.version, ...change }, { via: 'click' });
  if (!r.ok) {
    if (refused) toast({ text: refused, kind: 'failed' });
    else toast(/stale|conflict|version/.test(r.error ?? '') ? { text: 'Someone changed it meanwhile. Copy your text and open it again.', kind: 'failed' } : refusal(r, 'Not saved'));
    return null;
  }
  const saved = (r.out as { doc?: Doc } | undefined)?.doc;
  return saved ?? { ...from, ...change, version: from.version + 1 };
}

function OneDoc({ id, search }: { id: string; search: DocSearch }) {
  const { data: doc } = useSuspenseQuery(docQuery(id));
  const versions = useQuery(docVersionsQuery(id));
  const requested = search.v !== doc.version ? search.v : undefined;
  const old = useQuery(docVersionQuery(id, requested ?? 0));
  const past = old.data;
  const body = unTitled(past?.body ?? doc.body, past?.title ?? doc.title);
  const outline = headings(body);
  // A locked doc changes only by an owner (docs-page.ts canChange; the server lets agent administrators too).
  const me = useQuery(meQuery).data;
  const owner = me?.role === 'owner';
  const canChange = owner || !doc.locked;
  const typable = canChange && !requested;

  const versionPick = (versions.data?.length ?? 0) > 1 && (
    <Menu
      align="start"
      trigger={
        <button type="button" className="btn btn-quiet ver-pick" title="Versions" data-target={`doc-version:${id}`}>
          v{requested ?? doc.version}
          <Icon name="chevdown" />
        </button>
      }
    >
      {versions.data?.map((v) => (
        <MenuItem
          key={v.version}
          label={`v${v.version}`}
          meta={`${v.actor_name}, ${when(v.created_at)}`}
          on={v.version === (requested ?? doc.version)}
          onSelect={() => void press('docs.open', { doc: id, version: v.current ? undefined : v.version })}
        />
      ))}
    </Menu>
  );

  return (
    <Document
      title={past?.title ?? doc.title}
      path={`/library/${id}`}
      className="lib"
      state={requested && !past ? (old.isError ? 'fault' : 'loading') : 'ready'}
      reads={requested ? [old] : undefined}
      after={versionPick}
      onRename={typable ? (title) => void keep(doc, { title }) : undefined}
      more={
        !requested &&
        !doc.archived && (
          <PageMore>
            {owner && (
              <MenuItem
                label={doc.locked ? 'Unlock' : 'Lock'}
                onSelect={() => void press('docs.lock', { doc: id, version: doc.version, locked: !doc.locked }, doc.locked ? 'Not unlocked' : 'Not locked')}
              />
            )}
            <MenuItem label="Archive" onSelect={() => void press('docs.archive', { doc: id, version: doc.version, archived: true }, 'Not archived')} />
          </PageMore>
        )
      }
      side={outline.length > 1 ? <Outline items={outline} /> : undefined}
      body={
        <>
          <p className="read-by">
            <Face actor={past ? past.actor : doc.updated_by_id} name={past ? past.actor_name : doc.updated_by_name} />
            <b>{past ? past.actor_name : doc.updated_by_name}</b>
            <span>{when(past ? past.created_at : doc.updated_at)}</span>
          </p>
          {/* a page loaded afresh draws before it knows the person, whose unsaved text this may be */}
          {typable && me ? <TypeHere doc={doc} who={me.id} /> : <Markdown text={body} />}
        </>
      }
      foot={
        past && (
          <>
            <Button variant="quiet" onClick={() => press('docs.open', { doc: id })}>
              Latest
            </Button>
            {canChange && (
              <Button variant="primary" onClick={() => press('docs.restore', { doc: id, version: past.version })}>
                Restore
              </Button>
            )}
          </>
        )
      }
    />
  );
}

/** The text as it reads; pressed (or reached by Tab), the same place takes typing, and leaving it saves. A drag selects
    the words instead. A refused save keeps what was typed. A link in the text still opens. */
function TypeHere({ doc, who }: { doc: Doc; who: string }) {
  // What is typed is kept on this device, with the version it was typed on, until a save of it is answered. Left there
  // by a reload, a closed tab or a refusal, it comes back here the next time this person opens the doc: straight into
  // the editor while the doc is still that version, and otherwise beside the newer text, which no blur may overwrite;
  // the person uses it or drops it.
  const key = docDraftKey(who, doc.id);
  // text typed on a version someone changed since, apart from what is typed now, so typing on never covers it
  const staleKey = `${key}:stale`;
  const [left] = useState(() => {
    const was = readDocDraft(key);
    if (!was || was.version === doc.version) return was?.text === doc.body ? null : was;
    dropDocDraft(key);
    // the same words: the save landed, though its answer never came
    if (was.text !== doc.body) typeDocDraft(staleKey, was);
    return null;
  });
  const [stale, setStale] = useState(() => readDocDraft(staleKey));
  // The doc as typing began: a save shows at once and a refusal puts it back, but the version sent stays this one.
  const [typing, setTyping] = useState<{ from: Doc; text: string; back?: true } | null>(() => (left ? { from: doc, text: left.text, back: true } : null));
  const textRef = useRef(typing?.text ?? '');
  const focusedRef = useRef(false);
  // a pointer is what focused the text: its click says whether to type there, or to leave the words it selected
  const pointed = useRef(false);
  // where the cursor goes once the editor is there; null when it takes no focus
  const caret = useRef<number | null>(null);
  // text the iPhone keyboard's drag left unsaved stays on screen, and is saved when the doc is left
  const { hold, release } = useKeyboardHold();
  const start = (at: number) => {
    caret.current = at;
    focusedRef.current = true;
    textRef.current = doc.body;
    setTyping({ from: doc, text: doc.body });
  };
  const dropStale = () => {
    dropDocDraft(staleKey);
    setStale(null);
  };
  const kept = stale && (
    <div className="doc-held" role="status">
      <span>Your text from before was not saved: this doc changed meanwhile.</span>
      <Button
        variant="quiet"
        onClick={() => {
          textRef.current = stale.text;
          typeDocDraft(key, { text: stale.text, version: doc.version });
          setTyping({ from: doc, text: stale.text, back: true });
          dropStale();
        }}
      >
        Use mine
      </Button>
      <Button variant="quiet" onClick={dropStale}>
        Drop it
      </Button>
    </div>
  );
  if (!typing)
    return (
      <>
        {kept}
        <div
          className="doc-type"
          tabIndex={0}
          aria-label="Text"
          onPointerDown={() => {
            pointed.current = true;
          }}
          onFocus={(e) => {
            if (e.target === e.currentTarget && !pointed.current) start(0);
          }}
          onBlur={(e) => {
            // still the page's focus when only the window lost it: coming back to it is no Tab into the text
            if (document.activeElement !== e.target) pointed.current = false;
          }}
          onKeyDown={(e) => {
            if (e.key !== 'Enter' || e.target !== e.currentTarget) return;
            e.preventDefault();
            start(0);
          }}
          onClick={(e) => {
            const on = e.target as Element;
            // a link or a code block's button does its own work, and so does what it opens over the page
            if (!e.currentTarget.contains(on) || on.closest('a, button')) return;
            if (getSelection()?.isCollapsed === false) return;
            start(pressedAt(e.currentTarget, doc.body, doc.title));
          }}
        >
          <Markdown text={unTitled(doc.body, doc.title)} />
        </div>
      </>
    );
  const done = async () => {
    const savedText = typing.text;
    const savedFrom = typing.from;
    if (savedText === savedFrom.body) {
      if (!focusedRef.current && textRef.current === savedText) setTyping(null);
      return;
    }
    const next = await keep(savedFrom, { body: savedText });
    if (!next) return;
    savedDocDraft(key, savedText, next.version);
    if (!focusedRef.current && textRef.current === savedText) {
      setTyping(null);
    } else {
      setTyping((cur) => (cur ? { text: cur.text, from: next.version >= cur.from.version ? next : cur.from } : null));
    }
  };
  return (
    <>
      {typing.back && (
        // pressing these is no leaving of the text, which would save it first
        <div className="doc-held" role="status" onMouseDown={(e) => e.preventDefault()}>
          <span>Your text from before is not saved yet.</span>
          <Button variant="quiet" onClick={done}>
            Save
          </Button>
          <Button
            variant="quiet"
            onClick={() => {
              dropDocDraft(key);
              setTyping(null);
            }}
          >
            Drop it
          </Button>
        </div>
      )}
      <textarea
        className="doc-text t-read"
        aria-label="Text"
        ref={(el) => {
          const at = caret.current;
          if (!el || at === null) return;
          caret.current = null;
          // the place first: focus then scrolls to it
          el.setSelectionRange(at, at);
          el.focus();
        }}
        value={typing.text}
        onFocus={() => {
          focusedRef.current = true;
          release();
        }}
        onChange={(e) => {
          const v = e.target.value;
          textRef.current = v;
          if (v === typing.from.body) dropDocDraft(key);
          else typeDocDraft(key, { text: v, version: typing.from.version });
          setTyping((cur) => (cur ? { ...cur, text: v } : null));
        }}
        onBlur={() => {
          focusedRef.current = false;
          const from = typing.from;
          const later = () => {
            const text = textRef.current;
            if (text === from.body) return;
            void keep(from, { body: text }, 'Not saved. Your text is kept: open the doc again to finish it.').then((saved) => {
              if (saved) savedDocDraft(key, text, saved.version);
            });
          };
          // a background iOS app can be ended without a word: what is typed is stored before anything else
          storeDocDrafts();
          if (!hold(later)) void done();
        }}
        spellCheck
      />
    </>
  );
}

function Outline({ items }: { items: { id: string; text: string }[] }) {
  return (
    <nav className="outline" aria-label="Outline">
      {items.map((h) => (
        <a key={h.id} href={`#${h.id}`}>
          {h.text}
        </a>
      ))}
    </nav>
  );
}

/** The same page, empty: the title in the head, the text under it. Naming it makes the doc, with what is typed so far,
    and opens it. Until then this browser keeps the text, and it is here again when the person comes back. */
function NewDoc() {
  const key = docDraftKey(useSuspenseQuery(meQuery).data.id, 'new');
  const [body, setBody] = useState(() => readDocDraft(key)?.text ?? '');
  const make = async (title: string) => {
    if (await press('docs.create', { title, body }, 'Not made')) savedDocDraft(key, body, 0);
  };
  return (
    <Document
      title="Title"
      path="/library/new"
      className="lib"
      onRename={(title) => void make(title)}
      body={
        <>
          {body && <p className="read-note t-small">Kept in this browser only. Give it a title to make the doc.</p>}
          <textarea
            className="doc-text t-read"
            aria-label="Text"
            value={body}
            onChange={(e) => {
              const text = e.target.value;
              setBody(text);
              if (text) typeDocDraft(key, { text, version: 0 });
              else dropDocDraft(key);
            }}
            placeholder="Write here"
            spellCheck
          />
        </>
      }
    />
  );
}

/** A link in an outside doc's text, made whole against where the doc lives (old docs-page.ts): `guide.md`, `../x`
    and `/x` resolve against `base` (its citation, without query or fragment); an address, `#part` or `//host` stays. */
export function wholeLinks(text: string, base: string): string {
  const root = base.split('?')[0]?.split('#')[0] ?? base;
  return text.replace(/(!?\[[^\]]*\]\()([^()\s]+)(\))/g, (all, open: string, href: string, close: string) => {
    if (/^[a-z][a-z0-9+.-]*:|^#|^\/\//i.test(href)) return all;
    try {
      return open + new URL(href, root).href + close;
    } catch {
      return all;
    }
  });
}

/** A doc read from an outside source: shown as it was read (at `revision`, the commit a link saw, when one is given),
    never edited here. Its relative links lead to where it lives. */
function OutsideDoc({ id, revision }: { id: string; revision: string | undefined }) {
  const { data: doc } = useSuspenseQuery(revision ? externalDocAtQuery(id, revision) : externalDocQuery(id));
  return (
    <Document
      title={doc.title}
      path={`/library/ext:${id}`}
      className="lib"
      actions={
        doc.citation_url && (
          <a className="ib" href={doc.citation_url} target="_blank" rel="noreferrer" aria-label="Open where it lives" title="Open where it lives">
            <Icon name="popout" />
          </a>
        )
      }
      body={
        <>
          <p className="read-by">
            <b>{doc.source_title}</b>
            <span>{doc.path}</span>
            {doc.commit && <span title={doc.commit}>{doc.commit.slice(0, 7)}</span>}
            {doc.last_checked_at && <Ago at={doc.last_checked_at} />}
          </p>
          {doc.reference_notice && <p className="read-note t-small">{doc.reference_notice}</p>}
          <Markdown text={doc.citation_url ? wholeLinks(doc.content, doc.citation_url) : doc.content} />
        </>
      }
    />
  );
}
