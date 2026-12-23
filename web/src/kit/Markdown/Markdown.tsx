import { Fragment, useState, type ReactNode } from 'react';
import { Lexer, Tokenizer, type MarkedToken, type Token, type Tokens } from 'marked';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { Viewer } from '@/kit/Viewer';
import { ChatCode, ChatDiff } from './Code';
import { MATH, type MathToken } from './math';
import { ChatDiagram, ChatMath } from './Figures';
import './Markdown.css';

/* The one Markdown: a chat message (compact) and a doc or a skill (the reading page's `.read` parts). marked's lexer
   reads the text (GFM) and this file draws its tokens as React elements, never as HTML, so raw HTML in the text shows
   as text. Links keep to safe addresses; anything else shows as its words. Images only from the app's own /api/: a
   picture from anywhere else would call that server the moment the text is drawn (a way to leak what a message
   holds), so it shows as a link to press. Never cut: a message shows in full. Every fenced block sits in the same well
   (Code.tsx), wherever the text is drawn: a page, a library sheet or a full-screen layer. A chat also draws diffs,
   Mermaid diagrams and `$$` formulas once its message has settled (Figures.tsx). */

const SAFE_URL = /^(https?:|mailto:|\/|#)/i;
const SAFE_SRC = /^\/api\//i;
const OUTSIDE = /^(https?:)?\/\//i;
const away = { target: '_blank', rel: 'noreferrer' };

/** No HTML: a tag is not read as one, so it stays in the text and shows as written. */
class NoHtml extends Tokenizer {
  override html() {
    return undefined;
  }
  override tag() {
    return undefined;
  }
}
const DOC = { gfm: true, tokenizer: new NoHtml() };
const CHAT = { ...DOC, breaks: true, extensions: MATH };
const FLOW = { ...CHAT, breaks: false };
const lex = (text: string, compact = false, flow = false) =>
  Lexer.lex(text, compact ? (flow ? FLOW : CHAT) : DOC) as MarkedToken[];

// ---------------------------------------------------------------- headings

const slug = (s: string) =>
  s
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '') || 'part';

/** Each first- or second-level heading of the text's top level, with an id kept unique. */
function ids(tokens: MarkedToken[]) {
  const used = new Set<string>();
  const out = new Map<Tokens.Heading, string>();
  for (const t of tokens) {
    if (t.type !== 'heading' || t.depth > 2) continue;
    let id = slug(t.text);
    for (let i = 2; used.has(id); i++) id = `${slug(t.text)}-${i}`;
    used.add(id);
    out.set(t, id);
  }
  return out;
}

export interface Heading {
  id: string;
  text: string;
}

/** The first- and second-level headings, for an outline beside the text; ids match what `Markdown` gives them. */
export function headings(text: string): Heading[] {
  return [...ids(lex(text))].map(([t, id]) => ({ id, text: t.text.trim() }));
}

// ---------------------------------------------------------------- links

/** Every safe link the text draws, in reading order, read from the same tokens `Markdown` draws (a bare address
    before a period counts; one inside code does not). */
export function linksIn(text: string, compact = false): string[] {
  const out: string[] = [];
  const walk = (tokens: Token[] | undefined) => {
    for (const t of (tokens ?? []) as MarkedToken[]) {
      if (t.type === 'link' && SAFE_URL.test(t.href)) out.push(t.href);
      if (t.type === 'list') t.items.forEach((it) => walk(it.tokens));
      else if (t.type === 'table') [t.header, ...t.rows].forEach((row) => row.forEach((cell) => walk(cell.tokens)));
      else if ('tokens' in t) walk(t.tokens);
    }
  };
  walk(lex(text, compact));
  return out;
}

// ---------------------------------------------------------------- drawing

/** Draws one safe link its own way (a chat's chips): its address, its words drawn, and whether the words are only the
    address written bare. Only addresses that pass SAFE_URL reach it. */
export type LinkRender = (href: string, words: ReactNode, bare: boolean) => ReactNode;

interface Ctx {
  compact: boolean;
  /** The text is whole (not a reply still being written): colour, diagrams and formulas may draw. */
  settled: boolean;
  ids: Map<Tokens.Heading, string>;
  link?: LinkRender;
}

/** A bare address (`https://…`, `<https://…>`) is written as its own words. */
const bareLink = (t: Tokens.Link) => t.raw === t.href || t.raw === `<${t.href}>` || t.text === t.href;

function inline(tokens: Token[] | undefined, k: string, c: Ctx): ReactNode[] {
  return (tokens as MarkedToken[] | undefined ?? []).map((t, i) => {
    const key = `${k}.${i}`;
    const kids = () => inline('tokens' in t ? t.tokens : undefined, key, c);
    switch (t.type) {
      case 'strong':
        return <b key={key}>{kids()}</b>;
      case 'em':
        return <em key={key}>{kids()}</em>;
      case 'del':
        return <s key={key}>{kids()}</s>;
      case 'codespan':
        return <code key={key}>{t.text}</code>;
      case 'br':
        return <br key={key} />;
      case 'link':
        if (SAFE_URL.test(t.href) && c.link) return <Fragment key={key}>{c.link(t.href, kids(), bareLink(t))}</Fragment>;
        return SAFE_URL.test(t.href) ? (
          <Link key={key} className="lnk" href={t.href} {...(OUTSIDE.test(t.href) && away)}>
            {kids()}
          </Link>
        ) : (
          <Fragment key={key}>{kids()}</Fragment>
        );
      case 'image':
        if (SAFE_SRC.test(t.href)) return <img key={key} className="md-img" src={t.href} alt={t.text} loading="lazy" />;
        if (OUTSIDE.test(t.href))
          return (
            <Link key={key} className="lnk" href={t.href} {...away}>
              {t.text || 'Picture'}
            </Link>
          );
        return t.text;
      case 'text':
        if (t.tokens) return <Fragment key={key}>{kids()}</Fragment>;
        return c.compact ? t.text : t.text.replace(/\s*\n\s*/g, ' ');
      default:
        return 'text' in t ? t.text : t.raw;
    }
  });
}

/** The language a fence names (`ts` of ```ts title), lower case; '' when it names none. */
const codeLang = (t: Tokens.Code) => (t.lang ?? '').trim().split(/\s+/)[0]!.toLowerCase();

function blocks(tokens: Token[], k: string, c: Ctx, tail?: ReactNode): ReactNode[] {
  const read = c.compact ? undefined : 't-read';
  return (tokens as MarkedToken[]).map((t, i) => {
    const key = `${k}.${i}`;
    if ((t as Token).type === 'math') return <ChatMath key={key} text={(t as unknown as MathToken).text} settled={c.settled} />;
    switch (t.type) {
      case 'paragraph':
        return (
          <p key={key} className={read}>
            {inline(t.tokens, key, c)}
            {i === tokens.length - 1 && tail}
          </p>
        );
      case 'text':
        return <Fragment key={key}>{inline(t.tokens ?? [t], key, c)}</Fragment>;
      case 'heading': {
        const kids = inline(t.tokens, key, c);
        if (c.compact)
          return (
            <p key={key}>
              <b>{kids}</b>
            </p>
          );
        return t.depth <= 2 ? (
          <h2 key={key} id={c.ids.get(t)} className="t-head">
            {kids}
          </h2>
        ) : (
          <h3 key={key} className="t-label">
            {kids}
          </h3>
        );
      }
      case 'code': {
        if (c.compact) return fence(t, key, c);
        // a doc's or a skill's block without a language is mostly written text (a template, a prompt): it wraps first
        const lang = codeLang(t);
        return <ChatCode key={key} text={t.text} lang={lang} settled={c.settled} wrap={!lang || undefined} />;
      }
      case 'hr':
        return <hr key={key} className="md-rule" />;
      case 'blockquote':
        return <blockquote key={key}>{blocks(t.tokens, key, c)}</blockquote>;
      case 'list': {
        const L = t.ordered ? 'ol' : 'ul';
        return (
          <L key={key} start={t.ordered && t.start !== 1 ? Number(t.start) : undefined}>
            {t.items.map((it, n) => (
              <li key={n} className={read}>
                {blocks(it.tokens, `${key}.${n}`, c)}
              </li>
            ))}
          </L>
        );
      }
      case 'checkbox':
        return t.raw;
      case 'table': {
        const table = (
            <table className="table">
              <thead>
                <tr>
                  {t.header.map((h, n) => (
                    <th key={n}>{inline(h.tokens, `${key}.h${n}`, c)}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {t.rows.map((r, n) => (
                  <tr key={n}>
                    {r.map((d, j) => (
                      <td key={j}>{inline(d.tokens, `${key}.${n}.${j}`, c)}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
        );
        return c.compact ? (
          <ChatTable key={key} table={table} />
        ) : (
          <div key={key} className="md-table">
            {table}
          </div>
        );
      }
      default:
        return null;
    }
  });
}

/** A fenced block in a chat, by the language its fence names. */
function fence(t: Tokens.Code, key: string, c: Ctx) {
  const lang = codeLang(t);
  if (lang === 'diff' || lang === 'patch') return <ChatDiff key={key} text={t.text} />;
  if (lang === 'math') return <ChatMath key={key} text={t.text} settled={c.settled} />;
  if (lang === 'mermaid' && c.settled) return <ChatDiagram key={key} text={t.text} />;
  return <ChatCode key={key} text={t.text} lang={lang} settled={c.settled} />;
}

/** A table in a chat scrolls sideways in the message; Expand shows it full screen, every column at its width. */
function ChatTable({ table }: { table: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="md-block">
      <div className="md-table">{table}</div>
      <span className="md-tools">
        <IconButton icon="expand" label="Expand" size="sm" quiet onClick={() => setOpen(true)} />
      </span>
      {open && (
        <Viewer open onClose={() => setOpen(false)} title="Table">
          <div className="md-table is-full">{table}</div>
        </Viewer>
      )}
    </div>
  );
}

export interface MarkdownProps {
  text: string;
  /**
   * A chat message: each line break kept, headings as strong lines, no reading-page classes. Otherwise a doc: its
   * headings are the page's h2 and h3 (the page head holds the h1) with ids for the outline.
   */
  compact?: boolean;
  /** With `compact`: written text (an instruction), whose wrapped lines run on in their paragraph as a doc's do. */
  flow?: boolean;
  /** Ends the last paragraph (a chat's typing dots). */
  tail?: ReactNode;
  /** Draws each safe link its own way (a chat's chips); a plain link when left out. */
  link?: LinkRender;
  /** A reply still being written: its code stays plain and its diagrams and formulas show as their source. */
  streaming?: boolean;
}

export function Markdown({ text, compact = false, flow = false, tail, link, streaming = false }: MarkdownProps) {
  const tokens = lex(text, compact, flow).filter((t) => t.type !== 'space' && t.type !== 'def');
  const tailOwn = tail != null && tokens[tokens.length - 1]?.type !== 'paragraph';
  return (
    <>
      {blocks(tokens, 'b', { compact, settled: !streaming, ids: ids(tokens), link }, tail)}
      {tailOwn && <p>{tail}</p>}
    </>
  );
}
