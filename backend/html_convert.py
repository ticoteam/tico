# pyright: strict
"""HTML to plain text and to Markdown, for every server path that reads HTML.

Lexbor (selectolax) builds the tree a browser would, as the HTML standard says (a missing </td>, </li> or </p> closes
where HTML says it does; a template's contents stay in the template), beautifulsoup4 holds it, and markdownify writes
the Markdown. markdownify is built on beautifulsoup4, so one tree serves both. Text that is never shown (script, style,
title and the like) is left out, and neither function runs or fetches anything the page names. Every pass over the
tree, and the parse, is linear in the page's size, whatever its shape.
"""

import html
from html.parser import HTMLParser
import re
import secrets

from bs4 import BeautifulSoup
from bs4.element import CData, NavigableString, PageElement, Tag
from markdownify import MarkdownConverter
from selectolax.lexbor import LexborHTMLParser, LexborNode

# Not "head": what a real head holds is either here (title, style, script) or has no text (meta, link, base).
HIDDEN = frozenset(("script", "style", "title", "noscript", "template", "svg", "iframe"))
BLOCKS = frozenset(
    "address article aside blockquote dd div dl dt figcaption figure footer h1 h2 h3 h4 h5 h6 header hr li main "
    "nav ol p pre section table tr ul".split()
)
AS_DIV = frozenset(("aside", "dd", "dt", "figure", "footer", "header", "main", "nav"))  # markdownify inlines these
BREAK, LINE = "\x00", "\x01"  # a block edge (runs of them are one line break) and a line break (each one counts)
ORDINAL = "data-tico-ordinal"  # an ordered list item's number, counted once per list


# Lexbor builds the tree as the standard says, and the standard's tree building is quadratic on some shapes: it looks
# down the open elements at block start tags and end tags, and reopens formatting elements an ancestor's end tag closed.
# So Lexbor never reads the page itself. The page is tokenized (html.parser, which follows the standard's tokenizer) and
# written out again balanced: every element closed by its own end tag, innermost first, at most DEPTH levels deep (Blink
# stops nesting at 512 too), with no comments and no attributes but the ones the converters read. Every "<" in text is
# escaped, so Lexbor reads exactly these tokens whatever state its tokenizer is in, and it can only close an element
# sooner than the balanced page does, never later: what it holds open stays within a small multiple of DEPTH, and with no
# attributes on formatting elements the standard keeps at most three alike to reopen.
DEPTH = 512
ATTRIBUTES = {"a": ("href",), "img": ("alt",), "ol": ("start",), "td": ("rowspan",), "th": ("rowspan",)}
NAME = re.compile(r"[a-z][a-z0-9:._-]*\Z")
VOID = frozenset(
    "area base basefont bgsound br col embed frame hr image img input keygen link meta param source track wbr".split()
)
UNWRITTEN = frozenset(("html", "head", "body"))  # Lexbor opens these; the first <body> is kept to leave head mode
RAW = frozenset(
    ("script", "style", "xmp", "iframe", "noembed", "noframes", "noscript", "textarea", "title", "plaintext")
)
DROPPED_TEXT = frozenset(("script", "style", "iframe", "noscript"))  # raw text that is never shown
AS_TEXT = frozenset(("xmp", "noembed", "noframes", "plaintext"))  # raw text that is shown: written as a span of text
# Skipped whole when met past DEPTH, so leaving their tags out cannot show what they hide.
HIDDEN_PAST_DEPTH = frozenset(("script", "style", "title", "noscript", "template", "svg", "iframe"))
# Elements the standard closes when another opens (or that close their own kind), each with the elements an open one
# must not be behind to be closed: the scopes of the standard's tree building, near enough. None: only the current one.
SCOPE = frozenset(("applet", "caption", "html", "table", "td", "th", "marquee", "object", "template"))
TABLE_SCOPE = frozenset(("html", "table", "template"))
CELLS, ROWS, SECTIONS = ("td", "th"), ("tr",), ("thead", "tbody", "tfoot")
HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
CLOSES: dict[str, tuple[tuple[tuple[str, ...], frozenset[str] | None], ...]] = {
    name: ((("p",), SCOPE | {"button"}),)
    for name in "address article aside blockquote center details dialog dir div dl fieldset figcaption figure footer "
    "form h1 h2 h3 h4 h5 h6 header hgroup hr listing main menu nav ol p plaintext pre search section summary table ul "
    "xmp li dd dt".split()
}
for name in HEADINGS:
    CLOSES[name] += ((HEADINGS, None),)
CLOSES["li"] += ((("li",), SCOPE | {"ol", "ul"}),)
CLOSES["dd"] = CLOSES["dt"] = CLOSES["dd"] + ((("dd", "dt"), SCOPE | {"dl"}),)
CLOSES["table"] += ((("table",), SCOPE - {"table"}),)
CLOSES["td"] = CLOSES["th"] = ((CELLS, TABLE_SCOPE),)
CLOSES["tr"] = ((CELLS, TABLE_SCOPE), (ROWS, TABLE_SCOPE))
for name in (*SECTIONS, "caption", "colgroup"):
    CLOSES[name] = ((CELLS, TABLE_SCOPE), (ROWS, TABLE_SCOPE), ((*SECTIONS, "caption", "colgroup"), TABLE_SCOPE))
CLOSES["option"] = ((("option",), None),)
CLOSES["optgroup"] = ((("option",), None), (("optgroup",), None))
CLOSES["rb"] = CLOSES["rtc"] = ((("rb", "rt", "rtc", "rp"), SCOPE | {"ruby"}),)
CLOSES["rt"] = CLOSES["rp"] = ((("rb", "rt", "rp"), SCOPE | {"ruby", "rtc"}),)
CLOSES["a"] = ((("a",), SCOPE - {"table"}),)
for name in ("button", "nobr", "select"):
    CLOSES[name] = CLOSES.get(name, ()) + (((name,), SCOPE),)
# Where an end tag looks for its element: the scope the standard checks it in.
END_SCOPES = {name: TABLE_SCOPE for name in ("table", *CELLS, *ROWS, *SECTIONS, "caption", "colgroup")}
END_SCOPES |= {"p": SCOPE | {"button"}, "li": SCOPE | {"ol", "ul"}, "template": frozenset()}
# SVG and MathML, where tags in raw text elements are still tags and "/>" closes any element, the elements in them whose
# contents are HTML again, and the HTML start tags that end them (as the standard's tree building does).
FOREIGN = ("svg", "math")
INTEGRATION = ("foreignobject", "desc", "title", "mi", "mo", "mn", "ms", "mtext", "annotation-xml")
BREAKOUT = frozenset(
    "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 head hr i img li listing menu meta "
    "nobr ol p pre ruby s small span strong strike sub sup table tt u ul var".split()
)
TABLE_PARTS = frozenset(("caption", "col", "colgroup", "tbody", "td", "tfoot", "th", "thead", "tr"))
# A script's text ends at its first </script>, unless an "<!--" opened an escape in which "<script" opened another.
SCRIPT_TOKENS = re.compile(r"<!--|-->|<(/?)script(?=[\t\n\f\r />])", re.I)


class _ScriptEnd:
    """Where a script's text ends, as the standard's script data states find it: html.parser's cdata mode calls
    search() as it would a pattern's."""

    @staticmethod
    def search(text: str, start: int) -> re.Match[str] | None:
        escaped = double = False
        at = start
        while token := SCRIPT_TOKENS.search(text, at):
            at = token.end()
            if token[0] == "<!--":
                escaped = True
                at = token.start() + 2  # its dashes can end the escape: "<!-->"
            elif token[0] == "-->":
                escaped = double = False
            elif token[1]:
                if not double:
                    return token
                double = False
            elif escaped:
                double = True
        return None


class _Balanced(HTMLParser):
    """The page as balanced HTML for Lexbor (see DEPTH). One pass; each element is opened and closed once, and the
    elements an end tag or a start tag closes are found from the last open element of each name."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True, scripting=True)
        self.out: list[str] = []
        self.names: list[str] = []  # the open elements, as the page names them
        self.written: list[str] = []  # and as they are written
        self.open: dict[str, list[int]] = {}  # where each name is open
        self.dropped: dict[str, int] = {}  # tags left out past DEPTH, so their end tags are left out too
        self.skipping, self.skipped = "", 0  # a hidden element met past DEPTH, and how deep in it
        self.skip_foreign: list[str] = []  # foreign roots (<svg>/<math>) opened inside a skipped subtree
        self.html = True  # whether the last start tag was met in HTML, not in SVG or MathML
        self.body_seen = False

    def _last(self, names: tuple[str, ...] | frozenset[str]) -> int:
        last = -1
        for name in names:
            if (at := self.open.get(name)) and at[-1] > last:
                last = at[-1]
        return last

    def _close(self, at: int) -> None:
        for name, written in zip(reversed(self.names[at:]), reversed(self.written[at:]), strict=True):
            self.out.append(f"</{written}>")
            self.open[name].pop()
        del self.names[at:], self.written[at:]
        if len(self.names) < DEPTH:
            self.dropped.clear()

    def _foreign(self) -> bool:
        root = self._last(FOREIGN)
        return root >= 0 and root > self._last(INTEGRATION)

    def set_cdata_mode(self, elem: str, *, escapable: bool = False) -> None:
        if not self.html:
            return
        super().set_cdata_mode(elem, escapable=escapable)
        if elem == "script":
            self.interesting = _ScriptEnd()  # ty: ignore[invalid-assignment] - html.parser only calls its search()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # In HTML, "/>" only closes void elements (and <svg>/<math> roots); in SVG or MathML it closes any element.
        self._start(tag, attrs, self_closing=True)
        if tag in RAW and self.html:
            self.set_cdata_mode(tag, escapable=tag in ("textarea", "title"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, self_closing=False)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        if self.skipping:
            if self.skip_foreign and (
                tag in BREAKOUT or (tag == "font" and {"color", "face", "size"} & {key for key, _ in attrs})
            ):
                self.skip_foreign.clear()
            foreign = self._foreign() or bool(self.skip_foreign)
            self.html = not foreign
            closed = self_closing and (foreign or tag in FOREIGN)
            if not closed and tag in FOREIGN and tag != self.skipping:
                self.skip_foreign.append(tag)
            self.skipped += tag == self.skipping and not closed
            return
        if (tag in BREAKOUT or (tag == "font" and {"color", "face", "size"} & {key for key, _ in attrs})) and (
            self._foreign()
        ):
            self._close(self._last(FOREIGN))
        self.html = not self._foreign()
        closed = self_closing and (not self.html or tag in FOREIGN)
        if tag == "body" and self.html and not self.body_seen and self._last(("template",)) < 0:
            self.body_seen = True
            self.out.append("<body>")
            return
        if tag in UNWRITTEN or (tag in TABLE_PARTS and self.html and self._last(("table", "template")) < 0):
            return  # the standard ignores a table's parts outside a table
        if self.html:
            for names, scope in CLOSES.get(tag, ()):
                at = self._last(names)
                if at >= 0 and (at == len(self.names) - 1 if scope is None else at > self._last(scope)):
                    self._close(at)
        written = "span" if tag in AS_TEXT or not NAME.match(tag) else tag
        kept: dict[str, str] = {}
        for key, value in attrs:
            if key in ATTRIBUTES.get(written, ()) and value and key not in kept:
                kept[key] = value
        start = f"<{written}" + "".join(f' {key}="{html.escape(value)}"' for key, value in kept.items())
        if tag in VOID:
            self.out.append(start + "/>")
        elif closed:  # "/>" closes only void and foreign elements, so it is written as an end tag either way
            self.out.append(f"{start}></{written}>")
        elif len(self.names) >= DEPTH:
            if tag in HIDDEN_PAST_DEPTH:
                self.skipping, self.skipped = tag, 1
            else:
                self.dropped[tag] = self.dropped.get(tag, 0) + 1
            self.out.append(" ")
        else:
            self.open.setdefault(tag, []).append(len(self.names))
            self.names.append(tag)
            self.written.append(written)
            self.out.append(start + ">")

    def handle_endtag(self, tag: str) -> None:
        if self.skipping:
            if self.skip_foreign and tag in ("br", "p"):
                self.skip_foreign.clear()
            elif self.skip_foreign and tag == self.skip_foreign[-1]:
                self.skip_foreign.pop()
                return
            if tag == self.skipping:
                self.skipped -= 1
                if not self.skipped:
                    self.skipping = ""
                    self.skip_foreign.clear()
            return
        if len(self.names) >= DEPTH and self.dropped.get(tag):
            self.dropped[tag] -= 1
            self.out.append(" ")
            return
        if tag in ("br", "p") and self._foreign():  # these end SVG or MathML as their start tags do
            self._close(self._last(FOREIGN))
        at = self._last((tag,))
        if at >= 0 and at >= self._last(FOREIGN) and self._foreign():  # in SVG or MathML, any open one of that name
            self._close(at)
            return
        if at < 0:
            if tag in ("p", "br"):  # the standard opens these for a stray end tag
                self.out.append("<p></p>" if tag == "p" else "<br/>")
            return
        if at > self._last(END_SCOPES.get(tag, SCOPE) - {tag}):  # behind a table or a cell, the standard ignores it
            self._close(at)

    def handle_data(self, data: str) -> None:
        if not self.skipping and not (self.written and self.written[-1] in DROPPED_TEXT):
            self.out.append(html.escape(data, quote=False))

    def handle_decl(self, decl: str) -> None:
        if decl[:7].lower() == "doctype":  # it decides quirks mode, which changes how a table meets a paragraph
            self.out.append("<!" + decl.replace("<", "").replace(">", "") + ">")


def _balanced(source: str) -> str:
    """`source` balanced for Lexbor (see DEPTH)."""
    parser = _Balanced()
    parser.feed(source)
    parser.close()
    return "".join(parser.out)


# Writing the tree out for beautifulsoup4's parser to read back as the same tree: the attributes the converters read and
# no other, element names that parser reads as written, and nothing its raw text or text-only modes would read anew.
EMPTIED = frozenset(("script", "style", "iframe", "noscript", "template", "svg"))  # hidden: an edge, their text gone
TEXT_ONLY = frozenset(("title", "textarea"))  # their text, escaped
# What that parser's tree builder never gives children (beautifulsoup4's own list): written without an end tag.
CHILDLESS = frozenset(
    "area base basefont bgsound br col command embed frame hr image img input isindex keygen link menuitem meta nextid "
    "param source spacer track wbr".split()
)


def _written(tree: LexborHTMLParser) -> str:
    """The tree as HTML that beautifulsoup4's parser reads back as the same tree (comments left out). Written without
    recursion, so a deeply nested page writes like any other."""
    out: list[str] = []
    stack: list[LexborNode | str] = [tree.root] if tree.root else []
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            out.append(node)
            continue
        if node.is_text_node:
            out.append(html.escape(node.text_content or "", quote=False))
            continue
        if not node.is_element_node:
            continue
        name = (node.tag or "").lower()
        children: list[LexborNode] = []
        child = node.last_child
        while child is not None:
            children.append(child)
            child = child.prev
        if not NAME.match(name) or (name in CHILDLESS and children):
            name = "span"
        attributes = node.attributes if name in ATTRIBUTES else {}
        kept = "".join(
            f' {key}="{html.escape(value)}"' for key in ATTRIBUTES.get(name, ()) if (value := attributes.get(key))
        )
        out.append(f"<{name}{kept}>")
        if name in CHILDLESS:
            continue
        if name in EMPTIED:
            out.append(f"</{name}>")
        elif name in TEXT_ONLY:
            out.append(f"{html.escape(node.text(), quote=False)}</{name}>")
        else:
            stack.append(f"</{name}>")
            stack.extend(children)
    return "".join(out)


def _soup(source: str) -> tuple[BeautifulSoup, str]:
    """The tree and the page's <title>. Lexbor, in C, builds the tree as the HTML standard says from the balanced page
    (lxml's parser turns the GIL back on in the free-threaded server, and html5lib's takes quadratic time on nested
    tags); beautifulsoup4's own parser reads back the tree Lexbor built, written out by _written."""
    tree = LexborHTMLParser(_balanced(source.replace(BREAK, "").replace(LINE, "")))
    soup = BeautifulSoup(_written(tree), "html.parser")
    return soup, " ".join(soup.title.get_text().split()) if soup.title else ""


def _words(root: PageElement, *, links: tuple[str, ...] = (), cell_separator: str = "") -> str:
    """The text under `root`: a line per block and per line break in the source, and a space at every other tag's
    edges, as the search index and the mail reader have always split words. Read without recursion, so a deeply
    nested page reads like any other."""
    out: list[str] = []
    stack: list[PageElement | str] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, NavigableString):
            if type(node) in (NavigableString, CData):  # comments, doctypes and declarations are not text
                out.append(node.replace("\n", LINE))
        elif isinstance(node, str):
            out.append(node)
        elif isinstance(node, Tag):
            if node.name == "br":
                out.append(LINE)
            elif node.name in HIDDEN:
                out.append(" ")
            else:
                edge = BREAK if node.name in BLOCKS else " "
                out.append(edge)
                if cell_separator and node.name in ("td", "th") and node.find_next_sibling(("td", "th")):
                    stack.append(cell_separator)
                stack.append(edge)
                if links and node.name == "a":
                    href = str(node.get("href") or "").strip()
                    if href.lower().startswith(links) and not any(char.isspace() for char in href):
                        stack.append(f" ({href})")
                stack.extend(reversed(node.contents))
    text = re.sub(r"[^\S\n]+", " ", "".join(out).replace("\r", ""))
    text = re.sub(r"[ \x00]*\x00[ \x00]*", "\n", text).replace(LINE, "\n")
    text = "\n".join(line.strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def to_text(source: str, *, links: tuple[str, ...] = (), cell_separator: str = "") -> tuple[str, str]:
    """(Readable plain text, title), with a line per block or table row. If requested, include matching link
    destinations and a separator between table cells."""
    soup, title = _soup(source)
    return _words(soup, links=links, cell_separator=cell_separator), title


class _Markdown(MarkdownConverter):
    def __init__(self) -> None:
        super().__init__(
            autolinks=False,
            bullets="-",
            escape_asterisks=False,
            escape_underscores=False,
            heading_style="atx",
            wrap=True,
            wrap_width=None,
        )
        # Where a table's cells and rows start and end. Random per conversion, so no text in the page can fake one.
        self.cell, self.end_cell, self.row, self.end_row, self.span = (
            f"\ue000{secrets.token_hex(8)}{n}\ue001" for n in "cCrRs"
        )

    def _hidden(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        return ""

    convert_iframe = convert_noscript = convert_svg = convert_template = convert_title = _hidden

    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        return str(el.get("alt") or "")  # the words, not a link to fetch

    def convert_video(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        return text  # its fallback words, not a poster image to fetch

    def convert_li(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """markdownify's list item, with the number counted once per list instead of once per item."""
        text = text.strip()
        if not text:
            return "\n"
        bullet = (str(el.get(ORDINAL)) if el.get(ORDINAL) else "-") + " "
        text = re.sub(r"^(.+)$", lambda line: " " * len(bullet) + line[1], text, flags=re.M)
        return bullet + text[len(bullet) :] + "\n"

    def convert_td(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        rows = str(el.get("rowspan") or "")
        span = min(int(rows), 1000) if rows.isascii() and rows.isdigit() and int(rows) > 1 else 1
        return self.cell + str(span) + self.span + " ".join(text.split()).replace("|", "\\|") + self.end_cell

    convert_th = convert_td

    def convert_tr(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        return self.row + text + self.end_row

    def convert_table(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """Every row, its first as the header, padded to the widest row; empty rows are dropped. A cell spanning rows
        leaves an empty cell in its column below, so later cells stay under their headings. Words in the table but in
        no cell go above it."""
        stray: list[str] = []
        spans: list[list[tuple[int, str]]] = []
        for part in text.split(self.row):
            row, _, after = part.rpartition(self.end_row)
            found: list[tuple[int, str]] = []
            for piece in row.split(self.cell):
                cell, _, outside = piece.rpartition(self.end_cell)
                if _:
                    span, _, words = cell.partition(self.span)
                    found.append((int(span), words))
                stray.append(outside)
            stray.append(after)
            spans.append(found)
        lead = " ".join(" ".join(stray).split())
        cells: list[list[str]] = []
        below: dict[int, int] = {}  # column -> rows a cell above still covers
        for row in (row for row in spans if row):
            laid: list[str] = []
            for span, words in row:
                while below.get(len(laid)):
                    below[len(laid)] -= 1
                    laid.append("")
                if span > 1:
                    below[len(laid)] = span - 1
                laid.append(words)
            for column in [c for c in below if c >= len(laid) and below[c]]:
                below[column] -= 1
            cells.append(laid)
        if not cells:
            return "\n\n" + lead + "\n\n"
        width = max(len(row) for row in cells)
        cells = [row + [""] * (width - len(row)) for row in cells]
        lines = ["| " + " | ".join(cells[0]) + " |", "|" + " --- |" * width]
        lines += ["| " + " | ".join(row) + " |" for row in cells[1:]]
        return "\n\n" + (lead + "\n\n" if lead else "") + "\n".join(lines) + "\n\n"


def _prepare(soup: BeautifulSoup, links: tuple[str, ...]) -> None:
    """Shape the tree for markdownify in one pass."""
    gone: set[int] = set()  # tags inside a nested table already turned into words
    for tag in soup.find_all(True):
        name = tag.name
        if id(tag) in gone:
            continue
        if name == "table" and any(parent.name == "table" for parent in tag.parents):
            # Markdown cannot nest tables: the inner table becomes its words, in order, in the outer cell.
            gone.update(map(id, tag.find_all(True)))
            tag.string = " " + " ".join(_words(tag).split()) + " "
            tag.name, tag.attrs = "span", {}
        elif name in AS_DIV:
            tag.name = "div"  # a block of its own, as markdownify writes a div
        elif name == "a":
            tag.attrs.pop("title", None)
            href = str(tag.get("href") or "").strip().lower()
            if not href or href.startswith("javascript:") or links and not href.startswith(links):
                tag.name, tag.attrs = "span", {}  # its words stay, as plain text with their spaces
        elif name == "ol":
            start = str(tag.get("start") or "")
            number = int(start) if re.fullmatch(r"[0-9]{1,9}", start) else 1
            for item in tag.find_all("li", recursive=False):
                item[ORDINAL] = f"{number}."
                number += 1
        elif re.sub(r"[\[\]:-]", "_", name) in ("soup", "fn_cache"):
            tag.name = "span"  # markdownify would call its own convert_soup or convert_fn_cache for these


def to_markdown(source: str, links: tuple[str, ...] = ()) -> tuple[str, str]:
    """(Markdown, title) of an HTML page. `links`: keep only links whose address starts with one of these (every link
    but javascript: when empty). A page nested deeper than markdownify can walk comes out as its plain text."""
    soup, title = _soup(source)
    _prepare(soup, links)
    try:
        return _Markdown().convert_soup(soup), title
    except RecursionError:
        return _words(soup), title
