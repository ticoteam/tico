"""Literal formatting checks for the built-in ask rule and supported format-only sentences."""

import re

from .hubdb_text import LINT_PATH
from .org_rules import ASKS_TO_A_PERSON

_FORMATS = {
    "markdown": ("markdown",),
    "file paths": ("paths",),
    "markdown or file paths": ("markdown", "paths"),
    "markdown and file paths": ("markdown", "paths"),
    "file paths or markdown": ("markdown", "paths"),
    "file paths and markdown": ("markdown", "paths"),
}

# Look for syntax that changes rendering. Keep ordinary punctuation, identifiers and escaped delimiters as prose.
_BLOCK = re.compile(
    r"(?m)^[ \t]{0,3}(?:#{1,6}(?:[ \t]|$)|>|(?:[-*+]|\d{1,9}[.)])[ \t]+\S|"
    r"`{3,}|~{3,}|(?:\*[ \t]*){3,}$|(?:-[ \t]*){3,}$|(?:_[ \t]*){3,}$)"
    r"|(?m:^[^\n]+\n[ \t]{0,3}(?:=+|-+)[ \t]*$)"
    r"|(?m:^.*\|.*\n[ \t]*\|?[ \t]*:?-+:?[ \t]*\|[ \t]*:?-+)"
)
_LINK = re.compile(r"\[[^\[\]\n]+\](?:\([^\n)]*\)|\[[^\[\]\n]*\])|(?m:^[ \t]{0,3}\[[^\[\]\n]+\]:[ \t]*\S)")
_INLINE = (
    re.compile(r"(?<!`)(`+)(?!`)[^`\n]+(?<!`)\1(?!`)"),
    re.compile(r"(?<!\*)(\*{1,3})(?![\s*])[^*\n]*?[^\s*]\1(?!\*)"),
    re.compile(r"(?<!\w)(_{1,3})(?![\s_])[^_\n]*?[^\s_]\1(?!\w|_)"),
    re.compile(r"(?<!~)~~(?![\s~])[^~\n]*?[^\s~]~~(?!~)"),
)
_ESCAPED = re.compile(r"\\[\\`*_{}\[\]()#+.!>~|-]")
_WEB_URL = re.compile(r"(?:\b(?:https?|ftp)://|\bwww\.)[^\s<>]+", re.I)
_LOCAL_PATH = re.compile(r"(?<![\w:/.-])(?:\.{1,2}|~|[a-z]:)/[\w.@-]|\bfile://[^\s<>]+", re.I)
# Common Unix root names are recognizable even alone. A dotted component also looks like a file;
# leave ambiguous slash words such as "and /or" as prose.
_ABSOLUTE = re.compile(
    r"(?<![\w:/.-])/(?:bin|boot|dev|etc|home|lib(?:32|64)?|media|mnt|opt|proc|root|run|sbin|srv|sys|tmp|"
    r"usr|var|Applications|Library|System|Users|Volumes|private|[\w@-]*\.[\w@-]+)(?![\w@/-]|\.\w)"
)
_RUNTIME_NAME = re.compile(r"(?<![\w./\\-])node\.js\b", re.I)
_ASK_RULE = ASKS_TO_A_PERSON.rstrip(".").casefold()
ASK_JUDGMENT = (
    "A bot's ask or task for a person is in plain words and says in one line why it matters. Choices are optional."
)


def judgment(sentence: str) -> str:
    """The built-in rule's clauses that need a model, without the format checks."""
    return ASK_JUDGMENT if _normalized(sentence) == _ASK_RULE else ""


def _normalized(sentence: str) -> str:
    return sentence.strip().rstrip(".").casefold().replace("’", "'")


def checks(sentence: str) -> tuple[str, ...]:
    """Recognize known sentences without guessing the meaning of arbitrary company rules."""
    text = _normalized(sentence)
    if text == _ASK_RULE:
        return ("markdown", "paths")
    for start in ("no ", "do not use ", "don't use ", "never use "):
        if text.startswith(start):
            return _FORMATS.get(text.removeprefix(start), ())
    return ()


def broken(formats: tuple[str, ...], output: str) -> bool:
    if "paths" in formats:
        plain = _WEB_URL.sub(" ", output)
        if _ABSOLUTE.search(plain) or _LOCAL_PATH.search(plain) or LINT_PATH.search(_RUNTIME_NAME.sub(" ", plain)):
            return True
    if "markdown" in formats:
        plain = _ESCAPED.sub("x", output)
        if _BLOCK.search(plain) or _LINK.search(plain):
            return True
        plain = _WEB_URL.sub(" ", plain)
        return any(pattern.search(plain) for pattern in _INLINE)
    return False
