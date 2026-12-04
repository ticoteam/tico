"""Wording rules for text the hub shows people.

The mechanical checks on what a bot puts in front of a person (no paths, ids, hashes or s3:// links), the shape of
approvals and support text, and repairs to generated prose. Whether an ask is clear and short is the team's rule "Asks
to a person" (org_rules.ASKS_TO_A_PERSON), judged once by the rule check, never here."""

import hashlib
import re


APPROVAL_FIELDS = {
    "send": ("to", "cc", "subject", "body_sha256", "mailbox"),
    "letter": ("letter_id", "approval_hash", "proof", "recipient", "return_address", "mail_class", "total_micros"),
    "spend": ("amount", "account", "what"),
    "publish": ("url", "content_sha256"),
    "merge": ("repo", "pr"),
    # A bot's own task cap (backend/task_caps.py): the pair; per_day null asks to remove the cap.
    "task_cap": ("sender", "receiver"),
    # The redesign's other proposal (backend/proposals.py checks its whole shape): a spend limit.
    "spend_limit": (),
    # A bot's mail sending a person has not approved (backend/proposals.py `MailAlert`, raised by Check health).
    "mail_alert": ("bot",),
    # A report to the Tico team (backend/modules/support/support.py `file_approved`): the message, its hash, and whether
    # the version and install ID go with it. Nothing else may: no email, no diagnostics bundle.
    "support": ("message", "content_sha256"),
}


SUPPORT_APPROVAL_KEYS = ("message", "content_sha256", "include_ids")
# A report's text, as Core checks it before a card or an OK holds it (lint_support, backend/assistant.py) and Support
# checks it again when it files (backend/modules/support/support.py clean_message): at most SUPPORT_MAX_MESSAGE
# characters, and no control or direction-changing character (CONTROL_CHARS).
SUPPORT_MAX_MESSAGE = 4000
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


# ----------------------------------------------------------------------------- lint
# `status: doing`, `owner:bot:cmo`. A colon that opens a plain clause ("the order status: it says pending") is prose.
LINT_CODES = re.compile(r"\b(owner|status)\s*:\s*(?!(?:it|this|that|the|an?|there|they|we|you|i)\b)[\w:./-]+", re.I)


# A bare reference number - `DC040302`, `03QEZT3C`, `#18823` - belongs in the details or a link.
# Dates, versions (3.5) and short model names are not identifiers.
LINT_IDENT = re.compile(
    r"(?<![\w/.-])(?:#\d{3,}|[A-Z]{1,4}-?\d{4,}|\d{6,}|(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8,})(?![\w/.-])"
)


# A waiting note is put in front of the person as the ask: a task or message id (`db14c907`, a uuid) or a commit
# hash (7 to 40 hex characters) is the bot's own shorthand, and so is a page of status. A run of hex needs a digit
# and a letter, so a word ("deadbeef", "defaced") or a plain number is not an id. One may end a sentence.
LINT_HEX_ID = re.compile(
    r"(?<![\w/.-])(?=[0-9a-f-]*\d)(?=[0-9a-f-]*[a-f])"
    r"(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){1,4}(?:[0-9a-f]{8})?|[0-9a-f]{7,40})(?![\w/-]|\.[\w/-])",
    re.I,
)


LINT_CURRENCY = "$£€¥"


# A year after a few letters (FY2026, CY2025, ES2022) or a standard's number (ISO27001) names a thing, not a record.
LINT_NAMED_NUMBER = re.compile(r"[A-Z]{1,4}-?(?:19|20)\d{2}|ISO-?\d+")


# A pull request is public and a person can look it up, so a line put in front of them may name one, in exactly the
# form "PR #1555". A bare "#1555" is still a reference number, also where it ends a sentence or follows a word
# ("Merge #1555.", "PR#1555", "#1555/files").
LINT_PR_REF = re.compile(r"(?<![\w#/.-])PR #\d+(?![\w#/-]|\.\w)")


LINT_BARE_REF = re.compile(r"(?<![&#/.-])#\d{3,}(?!\w)")


LINT_S3 = re.compile(r"\bs3://\S*", re.I)


LINT_PATH = re.compile(
    r"(?<![\w:/.-])(?:~|\.{1,2})?/[\w.@-]+/[\w.@/-]*"  # /Users/x, ~/x, ./x/y
    r"|(?<![\w\\.-])[A-Za-z]:\\[\w.@\\-]+"  # C:\Users\x
    r"|(?<![\w/.-])[\w.-]+(?:/[\w.-]+)+\.[A-Za-z][\w]{0,4}\b"  # reports/x.md
    r"|\b(?!(?-i:[A-Z][\w-]*\.(?:js|ts))\b)[\w-]+\.(?:py|js|cjs|mjs|ts|tsx|md|json|ya?ml|toml|sh|sql|log|ipynb)\b",  # not Node.js
    re.I,
)


LINT_TOOL = re.compile(
    r"\b(?:hub|tico)\s+(?:task|message|question|approval|note|chat|doc|file|goal|kpi|bot|routine|update|tool|calendar|meeting|support|team|tag|human|group|conversation|whoami|sql)\b|(?<![\w-])--[a-z][\w-]*|\b[a-z][a-z0-9]*_[a-z0-9_]+\b|`[^`]+`"
)


# Error output a bot pasted: a traceback, an exception or error class name (bare or with its message), an exit code, an
# HTTP error status. "an error in the invoice" is prose; "TypeError", "ValueError: bad date" and "HTTP 502" are the
# bot's own record, so they go under Details.
LINT_ERROR = re.compile(
    r"\bTraceback\b|(?-i:\b[A-Z]\w*(?:Error|Exception)\b)|(?-i:\b(?:ERROR|FATAL|PANIC|Error|Fatal)\b)\s*:"
    r"|\bexit(?:ed)?\s+(?:code|status)\s+-?\d+|\bHTTP\s*[45]\d\d\b|(?-i:\bE[A-Z]{3,}\b)(?=:)"
    r"|\bstack ?trace\b",
    re.I,
)


def lint_plain(text):
    """What in `text` belongs under Details, not in front of a person, empty when nothing does: an s3:// link, an id
    or hash (a pull request named "PR #1555" is neither), a file path, a tool or field name, or error output. It holds
    for every line a card shows above Details (plain_ask_refusal)."""
    text = str(text or "").strip()
    problems = []
    m = LINT_S3.search(text)
    if m:
        problems.append(f'has an s3:// link: "{m.group(0)}"')
    plain = LINT_PR_REF.sub("PR", LINT_S3.sub(" ", re.sub(r"https?://\S+", " ", text)))
    m = (
        LINT_HEX_ID.search(plain)
        or next(
            (
                i
                for i in LINT_IDENT.finditer(plain)
                if not (i.start() and plain[i.start() - 1] in LINT_CURRENCY)
                and not LINT_NAMED_NUMBER.fullmatch(i.group(0))
            ),
            None,
        )
        or LINT_BARE_REF.search(plain)
    )
    if m:
        problems.append(f'has an id or hash: "{m.group(0)}"')
    m = LINT_PATH.search(plain)
    if m:
        problems.append(f'has a file path: "{m.group(0)}"')
    m = LINT_TOOL.search(plain) or LINT_CODES.search(plain)
    if m:
        problems.append(f'has a tool or field name: "{m.group(0)}"')
    m = LINT_ERROR.search(plain)
    if m:
        problems.append(f'has error output: "{m.group(0)}"')
    return problems


def person_ask_of_body(body, title=""):
    """The ask in a task given to a person: the body's first paragraph, after a first line that only repeats the
    title. The rest of the body is details. A body that is only the title is that ask."""
    lines = str(body or "").strip().splitlines()
    if len(lines) > 1 and str(title or "").strip() and lines[0].strip() == str(title).strip():
        lines = lines[1:]
    return re.split(r"\n\s*\n", "\n".join(lines).strip(), maxsplit=1)[0].strip()


# The most an ask to a person may hold: a sanity bound on what one card carries, not a rule of style.
ASK_MAX_CHARS = 4000


def plain_ask_refusal(text: object, *, plan: bool = False) -> str:
    """What must change before a bot's ask goes in front of a person, "" when nothing must: it says something, fits
    ASK_MAX_CHARS, holds no key (task_text_keys.found: the refusal never repeats it), and carries nothing lint_plain
    finds. One sentence the bot can act on in one rewrite. `plan`: the line is the server's, projected from an action
    plan's own fields (finance.store.tico.ok_line), whose amounts, accounts and dates are not a bot's ids: it keeps
    every check but lint_plain."""
    from . import task_text_keys

    text = str(text or "").strip()
    if not text:
        return "Write what you need from them."
    if len(text) > ASK_MAX_CHARS:
        return f"Keep the ask under {ASK_MAX_CHARS} characters, with detail in a page you show."
    if task_text_keys.found(text):
        return task_text_keys.REFUSED
    if plan:
        return ""
    problems = [f"the ask {p}" for p in lint_plain(text)]
    return f"Say it in plain words, with detail in a page you show: {'; '.join(problems)}." if problems else ""


def lint_approval(kind, payload):
    """Rule 7 for an approval: the payload is the exact thing, so every field must be there."""
    problems = []
    fields = APPROVAL_FIELDS.get(kind, ())
    if not isinstance(payload, dict):
        return [f"{kind} needs a payload object with {', '.join(fields)}"]
    for f in fields:
        if f not in payload or payload[f] in (None, ""):
            if f == "cc" and "cc" in payload:
                continue  # an empty Cc is a real answer
            problems.append(f"{kind} needs {f}")
    digest = payload.get("content_sha256")
    if kind == "publish" and digest not in (None, "") and not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
        # Every publisher compares against hashlib's hexdigest(), so any other shape could never publish.
        problems.append("content_sha256 must be 64 lower-case hex characters")
    if kind == "publish" and "@" in url_authority(payload.get("url")):
        # A card cuts a long field, so "https://trusted.example…@other.example" could hide the real host.
        problems.append("url must not carry a user name (user@host); give the plain address")
    if kind == "support":
        problems += lint_support(payload)
    if kind == "merge" and "merge needs pr" in problems:
        # A merge approval is for one pull request; a change with none is a decision for a person.
        problems[problems.index("merge needs pr")] = (
            "merge needs pr (the pull request number); for a change "
            "with no pull request, file a decision task for the person instead"
        )
    return problems


URL_SPECIAL = ("http", "https", "ws", "wss", "ftp", "file")


def url_authority(url):
    """The part of a url where user@ would go, read as a browser reads it; "" when there is none. After a web scheme a
    browser skips any run of "/" and "\\", or none ("https:a@b" is user a at host b); with no scheme, a leading pair of
    them makes the link leave the app for another host. A backslash later counts as part of it, so "https://a\\@b" is
    refused rather than guessed at."""
    text = re.sub(r"[\s\x00-\x1f]", "", str(url or ""))
    m = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):", text)
    rest = text[m.end() :] if m else text
    if m and m.group(1).lower() not in URL_SPECIAL and not rest.startswith("//"):
        return ""
    if not m and not re.match(r"[/\\]{2}", rest):
        return ""
    return re.split(r"[/?#]", rest.lstrip("/\\"), maxsplit=1)[0]


def lint_support(payload):
    """A support report is sent exactly as the person read it: the message already clean (support.clean_message would
    leave it unchanged), its SHA-256 matching, and nothing but the three keys."""
    problems = []
    extra = sorted(set(payload) - set(SUPPORT_APPROVAL_KEYS))
    if extra:
        problems.append(f"support takes only {', '.join(SUPPORT_APPROVAL_KEYS)}, not {', '.join(extra)}")
    message, digest = payload.get("message"), payload.get("content_sha256")
    if "include_ids" in payload and not isinstance(payload["include_ids"], bool):
        problems.append("include_ids must be true or false")
    if message in (None, ""):
        return problems
    if not isinstance(message, str):
        return problems + ["message must be a string"]
    if len(message) > SUPPORT_MAX_MESSAGE:
        problems.append(f"message must be at most {SUPPORT_MAX_MESSAGE} characters")
    if "\r" in message or CONTROL_CHARS.search(message) or message != message.strip():
        problems.append("message must be plain text with no control characters and no leading or trailing blank space")
    if digest not in (None, "") and not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
        problems.append("content_sha256 must be 64 lower-case hex characters")
    elif digest and not support_text_matches(payload):
        problems.append("the message doesn't match content_sha256; send the exact message that will be sent")
    return problems


def support_text_matches(payload):
    """A support payload's message is still the one its hash names (SHA-256 of its UTF-8 bytes)."""
    message, digest = payload.get("message"), payload.get("content_sha256")
    if not isinstance(message, str) or not isinstance(digest, str):
        return False
    try:
        return hashlib.sha256(message.encode("utf-8")).hexdigest() == digest
    except UnicodeEncodeError:
        return False


LIBRARIAN_LITERAL = re.compile(
    r"^[ \t]{0,3}(?P<bf>`{3,})[^\n]*\n[\s\S]*?(?:^[ \t]{0,3}(?P=bf)`*[ \t]*$|\Z)"  # fenced code: the closing line
    r"|^[ \t]{0,3}(?P<tf>~{3,})[^\n]*\n[\s\S]*?(?:^[ \t]{0,3}(?P=tf)~*[ \t]*$|\Z)"  # is the same character only
    r"|^(?:(?: {4}|\t)[^\n]*(?:\n|\Z))+"  # indented code
    r"|(?<!`)(?P<ticks>`+)(?!`)[\s\S]*?(?<!`)(?P=ticks)(?!`)"  # code spans: equal-length backtick runs
    r"|\[[^\]\n]*\](?:\([^)]*\)|\[[^\]]*\])?"  # link labels, inline or reference
    r"|https?://\S+|[\w.-]+/[\w/.-]+"  # URLs and paths
    r'|"[^"]*"|“[^”]*”|‘[^’]*’|(?<!\w)\'[^\']+\'(?!\w)'  # quotes, also across lines
    r"|^[ \t]*>[^\n]*",
    re.M,
)  # blockquotes


JARGON = (
    (r"\bthrough the runner\b", "through Tico"),
    (r"\bstanding instructions\b", "Instructions"),
    (r"\bHub docs\b", "Tico docs"),
)


# "the runner pulls/syncs" is the Computer only when Tico context follows before the next semicolon or sentence
# end, even inside code or a link ("syncs `AGENTS.md`"); an athlete who pulls a hamstring stays one when the Tico
# word comes after a semicolon. Colons and dashes do not stop it: they can introduce what is synced.
RUNNER = re.compile(
    r"\bthe runner(?=\s+(?:pulls?|syncs?)\b[^.!?;\n]*?(?:\b(?:updates?|releases?|changes|instructions|"
    r"repository|repo|next run|Tico)\b|AGENTS?\.md))",
    re.I,
)


def _keep_case(found, new):
    """`new` in the case of the words it replaces: ALL CAPS, Title Case, Sentence case or lower."""
    if found.isupper():
        return new.upper()
    if found.istitle() and " " in found.strip():
        return new.title()
    return new[0].upper() + new[1:] if found[0].isupper() else new


def librarian_text(body):
    """Repair generated prose (Tico's own jargon only) while keeping code, links, quotes and blockquotes as written:
    the team's prose about its business (its company, coworkers, machines, a race runner) is a source fact."""
    body = str(body or "")
    literals = [m.span() for m in LIBRARIAN_LITERAL.finditer(body)]
    runners = {m.start() for m in RUNNER.finditer(body)}
    out, at = [], 0
    for start, end in literals + [(len(body), len(body))]:
        text = ""
        if at < start:
            text = re.sub(
                r"\bthe runner\b",
                lambda m, base=at: _keep_case(m[0], "the Computer") if base + m.start() in runners else m[0],
                body[at:start],
                flags=re.I,
            ).replace(r"\n", "\n")
            for old, new in JARGON:
                text = re.sub(old, lambda m, new=new: _keep_case(m[0], new), text, flags=re.I)
        out += [text, body[start:end]]
        at = end
    return "".join(out)
