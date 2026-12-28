"""HTML to text and to Markdown (backend/html_convert.py), the one path document import, the file search index and
the Gmail reader share."""

import pytest
from selectolax.lexbor import LexborHTMLParser

from backend import docs_import, html_convert
from backend.modules.channels.mail.mail_lib import gmail


def test_markdown_closes_tags_html_leaves_open_and_keeps_only_safe_parts():
    md, title = docs_import.from_html(
        "<title> My  page </title><ul><li>one<li>two<ol><li>a<li>b</ol></ul>"
        "<p>See <a href='javascript:alert(1)'>this</a> and <a href='https://acme.example' title='t'>that</a> "
        "<img src='data:image/png;base64,AAAA' alt='a chart'></p><pre>  x = 1\n  y = 2</pre><p>end"
        "<video poster='https://t.example/p.png'>clip</video>"
    )
    assert title == "My page"
    assert md == (
        "- one\n- two\n  1. a\n  2. b\n\n"
        "See this and [that](https://acme.example) a chart\n\n"
        "```\n  x = 1\n  y = 2\n```\n\nendclip\n"
    )


def test_a_page_nested_deeper_than_markdownify_walks_keeps_every_word():
    depth = 3000
    md, _ = html_convert.to_markdown("<div><b>" * depth + "deep words" + "</b></div>" * depth + "<p>after</p>")
    assert md.split() == ["deep", "words", "after"]


def lexbor_tree(page):
    """(deepest level, element count) of the tree Lexbor builds from the page as html_convert gives it to Lexbor."""
    deepest, count, stack = 0, 0, [(LexborHTMLParser(html_convert._balanced(page)).root, 0)]
    while stack:
        node, level = stack.pop()
        deepest, count = max(deepest, level), count + 1
        child = node.first_child
        while child is not None:
            stack.append((child, level + 1))
            child = child.next
    return deepest, count


def bomb(opening="", attribute=lambda k: f"a={k}", n=600):
    # Formatting elements the standard reopens in every later paragraph: n * n elements if Lexbor read it as written.
    tags = "".join(f"<i {attribute(k)}>" for k in range(n))
    return opening + "<p>" + tags + "</p>" + "<p>x</p>" * n


@pytest.mark.parametrize(
    "page",
    [
        "<div><b>" * 20_000 + "deep" + "</b></div>" * 20_000,
        bomb(),
        bomb("<!-->"),
        bomb("<!--->"),
        bomb("<noscript>"),
        bomb("<svg><plaintext/></svg>"),
        bomb("<svg><script/></svg>"),
        bomb("<math><style/></math>"),
        bomb("<svg><title/></svg>"),
        bomb(attribute=lambda k: f'a="<{k}"'),
        bomb().replace("</p>", "<script><!--<script>x</script>" + "</i>" * 16 + "</script></p>", 1),
        bomb().replace("</p>", "<script/>" + "</i>" * 16 + "</script></p>", 1),
        "<a>" * 20 + "<" + "a" * 50_000,
        "<svg>" + "<option>" * 1200 + "</svg>",
    ],
)
def test_lexbor_builds_a_bounded_tree_whatever_the_page_hides_its_tags_in(page):
    # The standard's tree building costs time per open element and per formatting element it reopens, so these pages
    # took seconds in Lexbor. Read balanced, its tree stays near DEPTH levels and within a few elements per tag.
    deepest, count = lexbor_tree(page)
    assert deepest <= html_convert.DEPTH + 4
    assert count <= 3 * page.count("<") + 8


def test_a_page_past_the_depth_limit_keeps_its_words_and_hides_what_it_hides():
    assert (
        html_convert.to_text("<div><b>" * 20_000 + "deep" + "</b></div>" * 20_000 + "<p>after</p>")[0] == "deep\nafter"
    )
    for hidden in (
        "<template><p>SECRET</p></template>",
        "<template><template>a</template>SECRET</template>",
        "<svg><text>SECRET</text></svg>",
        "<script>SECRET</script>",
        "<noscript><p>SECRET</p></noscript>",
    ):
        page = "<div>" * html_convert.DEPTH + hidden + "after"
        assert html_convert.to_text(page)[0] == "after"
        assert html_convert.to_markdown(page)[0] == "after"


def test_many_unclosed_font_tags_keep_the_links_after_them():
    md, _ = html_convert.to_markdown(
        "".join(f"<p><font color=red>Line {k}</p>" for k in range(18)) + '<p><a href="https://acme.example/pay">Pay</a>'
    )
    assert md.endswith("Line 17\n\n[Pay](https://acme.example/pay)")


def test_an_svg_holds_its_title_and_its_elements_to_itself():
    assert html_convert.to_text("<svg><title>Icon</title></svg><title>Page</title><p>body</p>") == ("body", "Page")
    md, _ = html_convert.to_markdown(
        "<svg>" + "<option>" * 1200 + "</svg><h1>Heading</h1><p><a href='https://acme.example'>link</a></p>"
    )
    assert md == "# Heading\n\n[link](https://acme.example)"


def test_an_html_tag_ends_an_svg_so_the_text_after_it_shows():
    # An SVG's contents are hidden, so where it ends decides what shows: HTML tags end it, as the standard says.
    assert html_convert.to_text("<svg><text>chart</text><p>shown</p></svg>")[0] == "shown"
    assert html_convert.to_text("<svg><font color=red>red</font></svg><math><mi>x</mi></p>y")[0] == "red x\ny"
    assert html_convert.to_text("<!DOCTYPE html>a</p>b</br>c<script><!--x--></script>d<menuitem>m</menuitem>")[0] == (
        "a\nb\nc d m"
    )


def test_a_template_inside_a_table_or_a_select_stays_hidden():
    for page in (
        "<table><template><tr><td>secret</td></tr></template><tr><td>real</td></tr></table>",
        "<select><template><option>secret</option></template><option>real</option></select>",
    ):
        assert html_convert.to_text(page)[0] == "real"
        assert "secret" not in html_convert.to_markdown(page)[0]


def test_text_a_browser_hides_stays_hidden_and_shown_raw_text_stays_text():
    # The script's text runs to its second </script>: an escaped "<!--<script>" holds the first one inside it.
    assert html_convert.to_text("a<script><!--<script>x</script>LEAK</script>b")[0] == "a b"
    # "/>" leaves an HTML script open, and closes one in SVG.
    assert html_convert.to_text("<script/>hidden</script>shown <svg><style/></svg><p>after</p>")[0] == "shown\nafter"
    assert html_convert.to_text("<xmp><b>x</b></xmp><textarea><i>y</i></textarea>")[0] == "<b>x</b> <i>y</i>"
    # A foreign element named like an empty HTML one, and a name no parser reads back, keep their text.
    assert html_convert.to_text("<math><image>kid</image></math><p><x<y>z</x<y></p>")[0] == "kid\nz"
    md, _ = html_convert.to_markdown("<a href='https://acme.example/?a=1&b=\"2\"' title=t>l</a> <img alt='A&quot;'>")
    assert md == '[l](https://acme.example/?a=1&b="2") A"'


def test_text_drops_hidden_parts_and_markup_and_keeps_a_line_per_block():
    text, title = html_convert.to_text(
        "<head><title>T</title><style>s{}</style></head><body><!-- note --><p title='a > b'>Hel<b>lo</b></p>"
        "<noscript>enable js</noscript><svg><text>chart</text></svg>"
        "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table><pre>l1\n  l2</pre>tail<br>after"
        "<script>x</script>end"
    )
    # Every tag edge splits words, as the search index and the mail reader always have.
    assert (text, title) == ("Hel lo\na b\nc\nl1\nl2\ntail\nafter end", "T")


def test_text_keeps_what_the_parser_leaves_in_an_implied_head():
    # With no <body> tag, the first element a head cannot hold opens the body, as a browser does.
    assert html_convert.to_text("<title>t</title><header>Visible</header>")[0] == "Visible"


def test_a_comment_over_the_parsers_node_limit_stays_hidden():
    md, _ = docs_import.from_html("<p>before</p><!--" + "c" * 11_000_000 + "--><p>after</p>")
    assert md == "before\n\nafter\n"


def test_mail_text_no_longer_shows_attribute_values_or_comments():
    # The regex stripper this replaced cut a tag at the first ">", so an attribute holding one leaked into the body.
    html = '<p data-x="{{a > b}}">Hi</p><!-- <p>draft</p> --><p>Bye</p>'
    assert gmail.strip_html(html) == "Hi\nBye"


def test_mail_keeps_the_sources_line_breaks_so_an_unsubscribe_line_is_found():
    payload = {
        "mimeType": "text/html",
        "body": {"data": "PHA-VGhhbmtzClVuc3Vic2NyaWJlOiBtYWlsdG86c3RvcEB4LmV4YW1wbGU8L3A-"},
    }
    text, html = gmail.body_text(payload)  # <p>Thanks\nUnsubscribe: mailto:stop@x.example</p>
    assert text == "Thanks\nUnsubscribe: mailto:stop@x.example"
    assert gmail.find_unsubscribe("", text, html) == (True, "mailto:stop@x.example")


def test_text_in_a_table_outside_its_cells_is_kept_and_cannot_fake_a_cell():
    md, _ = docs_import.from_html(
        "<table>stray<tr>pre<td>x</td>mid<td>a\x02b\x03c</td></tr>tail</table><table> </table><table>only text</table>"
    )
    # The HTML standard moves text a table holds outside its cells to just before the table, run together as a
    # browser shows it; a caption stays in the table and goes above the rows too.
    assert md == "straypremidtail\n\n| x | a\x02b\x03c |\n| --- | --- |\n\nonly text\n"
    md, _ = docs_import.from_html("<table><caption>Cap</caption><tr><td>| x |</td></tr></table>")
    assert md == "Cap\n\n| \\| x \\| |\n| --- |\n"


def test_tag_names_and_list_starts_markdownify_cannot_take_are_read_as_text():
    md, _ = docs_import.from_html(
        "<p>a<soup>b</soup><fn-cache>c</fn-cache></p><ol start='²'><li>x</ol><ol start=3><li>y<li>z"
    )
    assert md == "abc\n\n1. x\n\n3. y\n4. z\n"


def test_noscript_at_body_start_and_head_and_frameset_after_body_stay_consistent():
    spa = (
        "<!DOCTYPE html><html><head><title>App</title>"
        '<noscript><img alt="pixel"><div>head hidden</div></noscript></head>'
        "<body><noscript><div>You need to enable JavaScript to run this app.</div></noscript>"
        "<main><h1>Hello</h1></main></body></html>"
    )
    assert html_convert.to_text(spa) == ("Hello", "App")
    assert html_convert.to_markdown(spa) == ("# Hello", "App")
    assert html_convert.to_text(
        "<html><head><title>T</title></head><body><noscript>SECRET</noscript><p>ok</p></body></html>"
    ) == (
        "ok",
        "T",
    )
    assert html_convert.to_text(
        "<html><head><title>T</title></head><body><frameset><p>x</p></frameset></body></html>"
    ) == (
        "x",
        "T",
    )


def test_self_closing_slash_on_non_void_html_elements_is_ignored():
    deep = "<div>" * html_convert.DEPTH
    for page in (
        "<template/>SECRET</template>after",
        "<body><noscript/>SECRET</noscript>after</body>",
        deep + "<template/>SECRET</template>after",
        deep + "<template><template/>a</template>SECRET</template>after",
        deep + "<template><svg><template/></svg></template>after",
    ):
        assert html_convert.to_text(page)[0] == "after"
        assert "SECRET" not in html_convert.to_markdown(page)[0]
    assert html_convert.to_markdown('<a href="https://a.example"/>click</a>')[0] == "[click](https://a.example)"
    assert "| cell |" in html_convert.to_markdown("<table/><tr><td>cell</td></tr></table>")[0]
    assert html_convert.to_markdown('<a href="https://acme.example"><svg><a>hidden</a></svg>shown</a>')[0] == (
        "[shown](https://acme.example)"
    )


def test_closing_a_deep_subtree_clears_dropped_tags_for_later_markup():
    deep = "<div>" * html_convert.DEPTH
    end = "</div>" * html_convert.DEPTH
    for page in (
        deep + "<math>" + end + "<math></math><script><p>SECRET</p></script>after",
        deep + "<math>" + end + "<math></math><script/>SECRET</script>after",
        deep + "<math>" + end + "<math></math><style><p>SECRET</p></style>after",
    ):
        assert html_convert.to_text(page)[0] == "after"
        assert "SECRET" not in html_convert.to_markdown(page)[0]
    text, _ = html_convert.to_text(
        deep + "<a href=x>" + end + '<a href="https://acme.example">click</a><p>Normal</p>',
        links=("https://",),
    )
    assert text == "click (https://acme.example)\nNormal"
