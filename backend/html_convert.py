# pyright: strict
"""HTML to plain text and to Markdown, for every server path that reads HTML.

Lexbor (selectolax) builds the tree a browser would, as the HTML standard says (a missing </td>, </li> or </p> closes
where HTML says it does; a template's contents stay in the template), beautifulsoup4 holds it, and markdownify writes
the Markdown. markdownify is built on beautifulsoup4, so one tree serves both. Text that is never shown (script, style,
title and the like) is left out, and neither function runs or fetches anything the page names. Every pass over the
tree, and the parse, is linear in the page's size, whatever its shape.
"""

import html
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


# The standard's tree building looks down the open elements at every block start tag, and opens every formatting element
# still listed again for each run of text after its paragraph closed, so nesting is what a page's parse costs. Past
# these, a start tag and its end tag are left out (Blink stops nesting at 512 levels too).
DEPTH, FORMATTING_DEPTH = 512, 16
FORMATTING = frozenset("a b big code em font i nobr s small strike strong tt u".split())
# Never open (void), or closed by their next sibling or their table: none of these nests by repeating.
FLAT = frozenset(
    "area base br col embed hr img input keygen link meta param source track wbr basefont bgsound frame image "
    "p li dt dd option optgroup tr td th thead tbody tfoot caption colgroup rb rp rt rtc html head body".split()
)
# Comments, raw text (whose "tags" are text) and tags, for counting how deep a page nests. A tag ends at its first ">"
# or before the next "<", so no match reads past the next tag.
TOKENS = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|<(script|style|textarea|title|xmp|iframe|noembed|noframes|noscript)\b[^<>]*>.*?(?:</\1(?:[\t\n\f\r /][^<>]*)?>|\Z)"
    r"|<plaintext\b.*"
    r"|<(/?)([A-Za-z][^\t\n\f\r />]*)[^<>]*>",
    re.S | re.I,
)
# Writing the tree out for beautifulsoup4's parser to read back as the same tree: the attributes the converters read and
# no other, element names that parser reads as written, and nothing its raw text or text-only modes would read anew.
ATTRIBUTES = {"a": ("href",), "img": ("alt",), "ol": ("start",), "td": ("rowspan",), "th": ("rowspan",)}
NAME = re.compile(r"[a-z][a-z0-9:._-]*\Z")
EMPTIED = frozenset(("script", "style", "iframe", "noscript", "template"))  # hidden: kept as an edge, their text gone
TEXT_ONLY = frozenset(("title", "textarea"))  # their text, escaped
AS_TEXT = frozenset(("xmp", "noembed", "noframes", "plaintext"))  # shown raw text: a span of its text, escaped
# What that parser's tree builder never gives children (beautifulsoup4's own list): written without an end tag.
CHILDLESS = frozenset(
    "area base basefont bgsound br col command embed frame hr image img input isindex keygen link menuitem meta nextid "
    "param source spacer track wbr".split()
)


def _shallow(source: str) -> str:
    """`source` with the start and end tags past DEPTH levels of nesting (FORMATTING_DEPTH of formatting elements) left
    out, a space each so words stay apart. A page under the limits comes back unchanged."""
    if source.count("<") <= FORMATTING_DEPTH:
        return source
    opened: list[str] = []
    formatting = 0
    dropped: dict[str, int] = {}
    cuts: list[tuple[int, int]] = []
    for token in TOKENS.finditer(source):
        name = (token[3] or "").lower()
        if not name or name in FLAT:
            continue
        if token[2]:
            if dropped.get(name):
                dropped[name] -= 1
                cuts.append(token.span())
            elif name in opened:  # at most DEPTH long
                at = len(opened) - 1 - opened[::-1].index(name)
                formatting -= sum(1 for closed in opened[at:] if closed in FORMATTING)
                del opened[at:]
        elif len(opened) >= DEPTH or (name in FORMATTING and formatting >= FORMATTING_DEPTH):
            dropped[name] = dropped.get(name, 0) + 1
            cuts.append(token.span())
        else:
            opened.append(name)
            formatting += name in FORMATTING
    if not cuts:
        return source
    out: list[str] = []
    at = 0
    for start, end in cuts:
        out += (source[at:start], " ")
        at = end
    out.append(source[at:])
    return "".join(out)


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
        tag = name = (node.tag or "").lower()
        children: list[LexborNode] = []
        child = node.last_child
        while child is not None:
            children.append(child)
            child = child.prev
        if name in AS_TEXT or not NAME.match(name) or (name in CHILDLESS and children):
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
        elif name in TEXT_ONLY or tag in AS_TEXT:
            out.append(f"{html.escape(node.text(), quote=False)}</{name}>")
        else:
            stack.append(f"</{name}>")
            stack.extend(children)
    return "".join(out)


def _soup(source: str) -> tuple[BeautifulSoup, str]:
    """The tree and the page's <title>. Lexbor, in C, parses the page as the HTML standard says (lxml's parser turns the
    GIL back on in the free-threaded server, and html5lib's takes quadratic time on nested tags); beautifulsoup4's own
    parser reads back the tree Lexbor built, written out by _written."""
    tree = LexborHTMLParser(_shallow(source.replace(BREAK, "").replace(LINE, "")))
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
