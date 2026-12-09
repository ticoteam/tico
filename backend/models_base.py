"""The parts every request module shares (backend/models.py and its siblings): the Contract base, which forbids
unknown fields, and the field types more than one of them reads."""

# pyright: strict

from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
)


Text = Annotated[str, Field(min_length=1, max_length=200_000)]
ID = Annotated[str, Field(min_length=1, max_length=200)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)]


def repo_reference(value: object) -> str:
    """A bot repository as the operator wrote it: a bare name, `owner/name`, or an https URL.
    The environment's GitHub owner completes a bare name when one is configured."""
    repo = str(value or "").strip()
    if any(character.isspace() for character in repo):
        raise ValueError("A repository reference cannot contain spaces")
    if "://" in repo and not repo.startswith("https://"):
        raise ValueError("A repository URL must use https")
    return repo


Repo = Annotated[str, Field(max_length=200), AfterValidator(repo_reference)]


def is_probe_text(value: str | None) -> bool:
    """A literal placeholder, as opposed to an omitted optional note."""
    if value is None:
        return False
    text = value.strip()
    return len(text) < 3 or text.casefold() == "probe:"


class Contract(BaseModel):
    # defer_build: a model's validator is built when it is first used (a route's body, a model_validate), not when this
    # module is imported. The server imports about 300 of them on every start and many are only parts of others; the
    # schema, the validation and the OpenAPI document are the same either way (subclasses inherit this).
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, defer_build=True)


class VisualRef(Contract):
    """A file version attached to a message with the title it shows under (backend/visuals.py)."""

    ref: Annotated[StrictStr, Field(pattern=r"^[^@]+@[1-9][0-9]*$")]
    title: Annotated[StrictStr, Field(max_length=200)] = ""


Attachment = Annotated[StrictStr, Field(pattern=r"^[^@]+@[1-9][0-9]*$")] | VisualRef
# How a send reaches its bot (backend/delivery.py): steer into its running turn, queue right after it, or defer to its
# next turn there, waking it at the latest after `defer_for` (`<n>m`, `<n>h`, `<n>d` or `never`).
Delivery = Literal["steer", "queue", "defer"]
DeferFor = Annotated[str, Field(pattern=r"^(never|[1-9][0-9]{0,5}[mhd])$")]
