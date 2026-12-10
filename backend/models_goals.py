"""Requests about where the company is going (backend/models.py re-exports each): goals, goal proposals and the
strategy."""

# pyright: strict

from typing import Any, Literal

from pydantic import Field

from .models_base import ID, Contract


# Goals (backend/goals.py). `owner` is a bot slug, a person id,
# `me` or `company`; the colour is the owner's word with one sentence; a reading is a fact with an author.
class GoalCreate(Contract):
    title: str = Field(min_length=1, max_length=300)
    owner: ID
    parent_id: ID | None = None
    body: str = Field(default="", max_length=100_000)
    top: bool = False
    bet_id: ID | None = None  # the strategy bet this goal serves (backend/strategy.py)


class GoalStatus(Contract):
    status: Literal["red", "yellow", "green", "done", "dropped"]
    note: str = Field(default="", max_length=2000)


class GoalReopen(Contract):
    status: Literal["red", "yellow", "green", "auto"] | None = None
    note: str = Field(default="", max_length=300)
    undo: bool = False


class GoalUpdate(Contract):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: str | None = Field(default=None, max_length=100_000)
    parent_id: str | None = Field(default=None, max_length=200)  # "" unlinks it
    owner: ID | None = None
    rank: int | None = None
    top: bool = False
    bet_id: str | None = Field(default=None, max_length=200)  # "" unlinks it from its strategy bet
    # The owner's goals top to bottom once this one is placed (after a move, the new owner's): every rank it changes
    # is written with the move, in one transaction, or nothing is.
    order: list[ID] | None = Field(default=None, min_length=1, max_length=500)


class GoalRefresh(Contract):
    goal_ids: list[ID] | None = Field(default=None, max_length=500)


class GoalCheckin(Contract):
    body: str = Field(min_length=1, max_length=4000)
    signal: Literal["on_track", "at_risk", "off_track"] | None = None
    from_actor: str | None = Field(default=None, max_length=200)  # whose words these are, when recorded for them


class GoalProposalCreate(Contract):
    kind: Literal[
        "goal_wording",
        "flag",
        "goal_why",
        "strategy_draft",
        "brand_draft",
    ]
    goal_id: str | None = Field(default=None, max_length=200)
    payload: dict[Any, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=1000)


GoalProposal = GoalProposalCreate


class GoalProposalDecision(Contract):
    decision: Literal["confirm", "reject"]
    note: str = Field(default="", max_length=1000)
    why: str | None = Field(default=None, max_length=1000)  # a Why proposal confirmed as edited

    # A strategy realignment, per goal on the card: keep (the default), retire, or the id of the bet it moves to.
    moves: dict[str, str] | None = Field(default=None, max_length=200)


class GoalProposalReason(Contract):
    note: str = Field(max_length=1000)  # one line; backend/goals.py add_reason caps it at REASON_MAX after trimming


class GoalReadBack(Contract):
    """The whole plan the owner's Assistant reads back in their chat (backend/goal_read_back.py): each change an object
    with a `kind` (goal_create, goal_update, suggestion) and its fields. The
    bound is against runaway input, not a plan size (goal_read_back.MOST)."""

    changes: list[dict[Any, Any]] = Field(min_length=1, max_length=500)


class GoalWhy(Contract):
    why: str = Field(default="", max_length=1000)  # "" clears it: the goal is not tied to the vision


# The team's strategy (backend/strategy.py): it is edited a field at a time against the revision the writer read, the
# bets one by one, and every save is live. Lengths and shapes are checked there, where the refusal is recorded.
class StrategyDraft(Contract):
    revision: int
    guide: str | None = Field(default=None, max_length=40)
    summary: str | None = Field(default=None, max_length=2000)
    vision: str | None = Field(default=None, max_length=2000)
    sections: dict[Any, Any] | None = (
        None  # {serve, sell, proof, now, know, how, not, extra: {key: {title, body}}}, any
    )
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyVision(Contract):
    """The Strategy Owner saves the vision the owner sent on its vision question (backend/strategy.py
    save_asked_vision): the task that asks it and the vision, in the owner's words."""

    task: str = Field(min_length=1, max_length=128)
    vision: str = Field(min_length=1, max_length=2000)


class StrategyPublish(Contract):
    """Kept for older callers (backend/strategy.py publish): every save is live already."""

    note: str = Field(default="", max_length=2000)
    revision: int | None = None
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyDraftFrom(Contract):
    """Setup's research job: the team's website, the owner's own words, or both (backend/strategy_setup.py)."""

    url: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=4000)


class StrategyBetCreate(Contract):
    statement: str = Field(min_length=1, max_length=2000)
    why: str = Field(default="", max_length=20_000)
    rules_out: str = Field(default="", max_length=20_000)
    wrong_if: dict[Any, Any] | None = None  # {kind: text, text, check_by}
    cites: list[str] | None = Field(default=None, max_length=100)
    status: Literal["proposed", "active", "retired"] = "proposed"
    rank: int | None = None
    revision: int | None = None  # the draft's, when the writer wants a stale page refused
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyBetUpdate(Contract):
    statement: str | None = Field(default=None, max_length=2000)
    why: str | None = Field(default=None, max_length=20_000)
    rules_out: str | None = Field(default=None, max_length=20_000)
    wrong_if: dict[Any, Any] | None = None  # {} clears it
    cites: list[str] | None = Field(default=None, max_length=100)
    status: Literal["proposed", "active", "retired"] | None = None
    rank: int | None = None
    revision: int | None = None
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words
