# pyright: strict
"""Who built the change and who gave the second review, read from a Review page, and whether their makers differ.

Task #5996. The Review check's `maker` part asked the small decision model to find the builder's model and the second
review's model and compare their makers. On a page with an OpenAI primary review, a Claude Opus 5.5 builder (named in
the head commit's co-author trailer) and a Claude Opus 5.5 second review (named in a heading), it scored 0.18 to 0.57
over runs: under the 0.6 yes line, but sometimes a person's decision rather than not met. The comparison is now made
here, in code, and the model's `maker` answer is used only when this cannot decide (pipeline_judges._finish).

What a page says is attribution evidence, read sentence by sentence. A sentence's role words (`builder`, `co-author`,
`trailer`; `second review`, `second opinion`, `independent review`; `first`, `primary`, `lead`, `earlier`, `additional`
or `supplementary` review) bind the first model name after them, or a model name followed by `builder` or `built`. A
model name is a particular model with its version (Claude Opus 5.5, GPT-6.2 Sol, gpt-6-luna, claude-opus-5-5): a family
(Claude, GPT, Codex), a maker or a tool is not one. A second review the sentence says does not count is not the second
review. The result is one of:

- SAME: one builder maker and one second-review maker, and they are the same (two names, one maker, is SAME).
- DIFFERENT: one of each, and they differ. A first or supplementary review by any maker does not change it.
- MISSING: no builder model or no second-review model by name, or a maker no rule knows.
- CONFLICT: the page names more than one maker for the builder or for the second review.
- WRONG_HEAD: the second review's sentence names commits and none of them is a head the work is judged at.

Only SAME and DIFFERENT decide the part; the others never let it pass. Tico holds no run record that ties a review's
model to a role and a commit (the turn's model is not kept per commit), so there is no linked execution evidence to
prefer over the page yet.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from . import gateway_tiers as _gateway_tiers

# Part of a Review verdict's identity (task #5994): change it whenever a rule here changes what a page reads as, so a
# verdict stored under the old rules is not reused.
RULE = "review-makers-1"

SAME, DIFFERENT, MISSING, CONFLICT, WRONG_HEAD = "same", "different", "missing", "conflict", "wrong_head"
BUILDER, SECOND, OTHER = "builder", "second", "other"

# Each model family's first word and its maker: Tico's one table (gateway_tiers.MAKERS).
_GT: Any = _gateway_tiers
MAKERS: dict[str, str] = {str(word): str(maker) for word, maker in cast("tuple[tuple[str, str], ...]", _GT.MAKERS)}

# A model name: a family word, an optional tier word before the version, a version (never a dotted release like
# 1.0.92), and an optional tier word after it. "Claude Code", "Codex CLI" and "GPT" have no version and are not models.
_MODEL = re.compile(
    r"(?i)(?<![\w.-])(" + "|".join(sorted(MAKERS, key=len, reverse=True)) + r")"
    r"(?:[\s-]+(opus|sonnet|haiku|fable|pro|flash|large|small))?[\s-]*v?(\d+(?:[.-]\d+)?)(?!\.?\d)"
    r"(?:[\s-]+(sol|luna|terra|astra|codex|mini|nano|pro|flash|max|medium|high|low))?(?![\w-])"
)
# Role words, in the order they are tried where two start at one place. A review given as earlier, first, primary,
# additional or supplementary is OTHER before its "second review" can be read; a possessive "Builder's" names the
# builder only when a model follows it at once ("the Builder's Claude Opus 5.5"), never in "review of the Builder's
# change: GPT-6".
_CUES = (
    (
        OTHER,
        r"\b(?:earlier|additional|extra|supplementa(?:ry|l)|previous|prior|older|first|primary|lead)\s+"
        r"(?:[\w-]+\s+)?(?:review(?:er)?|opinion|check)s?\b",
    ),
    (
        SECOND,
        r"\bsecond[\s-]+(?:review(?:er)?|opinion)|\breviewer\s*2\b|\bseparate\s+check|"
        r"\bindependent\b(?:\s+(?:second\s+)?(?:review(?:er)?|check|run|child|opinion)s?\b)?",
    ),
    (
        BUILDER,
        r"\bbuil(?:der|t|d)\b(?!['’]s)|\bbuilder['’]s\s+(?=(?:anthropic\s+|openai\s+)?(?:"
        + "|".join(MAKERS)
        + r"))|\bbuilder['’]s\s+(?:head\s+)?commits?\b|\bco-?author|\bauthored\b|\btrailers?\b",
    ),
    ("review", r"\breview(?:er|ed|s)?\b"),
)
_CUE = re.compile("|".join(f"(?P<{name}>{said})" for name, said in _CUES), re.I)
# "the Claude Opus 5.5 builder", "Claude Opus 5.5 (Anthropic) built it"; never a heading run into the next line
# ("Second review: GPT-6 Luna Builder model: Claude Opus 5.5").
_BUILT_AFTER = re.compile(r"\s*(?:\([^)]*\)\s*)?(?:builder|built)\b(?!\s*(?:model\b|:))")
_VOID = re.compile(r"(?i)\bdoes(?: not|n['’]t) (?:count|satisfy|qualify)|\bnot the independent\b")
_SENTENCES = re.compile(r"(?<=[.!?;])\s+|\n+")
_SHA = re.compile(r"(?<![\w-])[0-9a-f]{7,40}(?![\w-])")


@dataclass(frozen=True)
class Attribution:
    """What a page says built the change and gave the second review: the outcome (SAME, DIFFERENT, MISSING, CONFLICT
    or WRONG_HEAD) and the model names found for each, as written."""

    outcome: str
    builder: tuple[str, ...] = ()
    second: tuple[str, ...] = ()


def maker_of(name: object) -> str:
    """The maker of a model name or identifier (`Claude Opus 5.5`, `claude-opus-5-5`, `codex:gpt-6-luna` ->
    `anthropic`, `anthropic`, `openai`), or "" when it is not a model name (a family, a tool, an unknown model)."""
    found = _MODEL.search(str(name or ""))
    return MAKERS[found.group(1).lower()] if found else ""


def _roles(sentence: str) -> list[tuple[str, str, str]]:
    """(role, model name, maker) for each model name a role word in this sentence binds."""
    cues = [(m.start(), str(m.lastgroup)) for m in _CUE.finditer(sentence)]
    out: list[tuple[str, str, str]] = []
    bound: set[int] = set()
    for m in _MODEL.finditer(sentence):
        role = ""
        before = [(at, name) for at, name in cues if at < m.start()]
        if before and before[-1][0] not in bound:
            bound.add(before[-1][0])
            role = before[-1][1]
        if _BUILT_AFTER.match(sentence, m.end()):
            role = BUILDER
        if role == SECOND and _VOID.search(sentence):
            role = OTHER
        if role in (BUILDER, SECOND):
            out.append((role, m.group(0), MAKERS[m.group(1).lower()]))
    return out


def _at_head(sentence: str, heads: list[str]) -> bool:
    """Whether the sentence names no commit, or names one of `heads` (a short hash is a start of the full one)."""
    named = [sha.lower() for sha in _SHA.findall(sentence)]
    return (
        not named or not heads or any(head.startswith(sha) or sha.startswith(head) for sha in named for head in heads)
    )


def attribute(text: object, heads: Iterable[object] = ()) -> Attribution:
    """Read the builder's and the second review's models from a page's text, and compare their makers. `heads` are
    the commits the work is judged at (the context's `heads`); a second review whose sentence names only other
    commits is WRONG_HEAD."""
    at = [str(head).lower() for head in heads if head]
    names: dict[str, list[str]] = {BUILDER: [], SECOND: []}
    makers: dict[str, set[str]] = {BUILDER: set(), SECOND: set()}
    wrong = False
    for sentence in _SENTENCES.split(str(text or "")):
        for role, name, maker in _roles(sentence):
            names[role].append(name)
            makers[role].add(maker)
            if role == SECOND and not _at_head(sentence, at):
                wrong = True
    built, second = tuple(dict.fromkeys(names[BUILDER])), tuple(dict.fromkeys(names[SECOND]))
    if wrong:
        outcome = WRONG_HEAD
    elif not makers[BUILDER] or not makers[SECOND]:
        outcome = MISSING
    elif len(makers[BUILDER]) > 1 or len(makers[SECOND]) > 1:
        outcome = CONFLICT
    else:
        outcome = SAME if makers[BUILDER] == makers[SECOND] else DIFFERENT
    return Attribution(outcome, built, second)
