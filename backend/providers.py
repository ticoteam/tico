"""Which AI providers this company uses, and the one place that maps provider -> runtime -> model.

Tico never assumes a vendor. The owner enables providers and picks a default runtime and model
during setup (Settings edits them later); env vars only seed that choice on first boot. Every
bot resolves its runtime and model in this order, and never falls through to a hardcoded vendor:

    the bot's own config -> the company default -> the first enabled provider's recommended
    model -> an error that says where to fix it

The stored choice is one owner-level record with a revision, so a stale editor is refused the
way a stale bot definition is, and every change leaves an event with the before and after.
"""

import json

from clients import harness_manifests as manifests

from . import gateway_tiers, models_preset
from .batch_work import shared_check
from .harnesses import RETIRED_RUNTIMES, attach_harnesses, normalize_fallback, retired
from .store import Problem
from . import bot_settings as BS

KEY = "providers"
# What a bot's config says when it has no opinion and follows the company default.
DEFAULT = "default"

# `runtime` is the host a runner starts (runner-rs/src/hosts/<runtime>.rs); `harness` names the tool
# manifest that installs it (runner-rs/harnesses/<harness>.toml). `login`, what the person types on the runner's
# machine to sign that runtime in, comes from the manifest. Providers with no CLI of their own share the
# catch-all runtime (`catch_all`): pi, reached with an OpenRouter API key. A provider with more than one CLI lists them
# all in `runtimes`, its own `runtime` first.
PROVIDERS = (
    {
        "id": "openai",
        "label": "OpenAI",
        "runtime": "codex",
        "harness": "codex",
        "detail": "Codex CLI, with a ChatGPT subscription or an OpenAI API key (OPENAI_API_KEY)",
    },
    {
        "id": "anthropic",
        "label": "Anthropic",
        "runtime": "claude",
        "harness": "claude-code",
        "detail": "Claude Code, with a Claude subscription or an Anthropic API key (ANTHROPIC_API_KEY)",
    },
    {
        "id": "google",
        "label": "Google",
        "runtime": "antigravity",
        "harness": "antigravity",
        "detail": "Antigravity, Google's agent CLI, signed in with a Google account",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "runtime": "pi",
        "harness": "pi",
        "detail": "The pi agent, with an OpenRouter API key in the shared secrets",
    },
    {
        "id": "moonshot",
        "label": "Kimi (Moonshot)",
        "runtime": "pi",
        "harness": "pi",
        "detail": "The pi agent, with an OpenRouter API key in the shared secrets",
    },
    {
        "id": "meta",
        "label": "Meta",
        "runtime": "pi",
        "harness": "pi",
        "detail": "The pi agent, with an OpenRouter API key in the shared secrets",
    },
    {
        "id": "mistral",
        "label": "Mistral",
        "runtime": "pi",
        "harness": "pi",
        "detail": "The pi agent, with an OpenRouter API key in the shared secrets",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "runtime": "pi",
        "harness": "pi",
        "catch_all": True,
        "detail": "The pi agent, with an OpenRouter API key in the shared secrets",
    },
    # Tico's own models through the Tico AI Gateway (clients/gateway.py): on only while the gateway connection is set
    # (backend/gateway_connection.py turns it on and off with the key); the pi agent reaches it with the gateway key.
    {
        "id": "tico",
        "label": "Tico models",
        "runtime": "pi",
        "harness": "pi",
        "gateway": True,
        "detail": "Tico's own models, with an Agent Tools key",
    },
)
PROVIDERS = tuple(
    {
        **row,
        "runtimes": tuple(row.get("runtimes") or (row["runtime"],)),
        "login": manifests.caps(row["runtime"]).get("terminal_login", ""),
    }
    for row in PROVIDERS
)
PROVIDER_BY_ID = {row["id"]: row for row in PROVIDERS}
# What a computer's model CLI is called, for the words on Health and in Settings.
RUNTIME_LABELS = {row["runtime"]: row["name"] for row in manifests.load().values() if row["id"] == row["runtime"]}
# The variables that sign a runtime's CLI in with no browser (`api_keys = "computer"`). A credential stored under one
# of these names can be given to every computer (backend/credentials.py `COMPUTERS`); a runner takes only the names it
# can sign in with.
MODEL_KEYS = {
    row["runtime"]: tuple(row["capabilities"]["api_key_env"])
    for row in manifests.load().values()
    if row["capabilities"]["api_keys"] == "computer"
}
# The runtime that serves every provider with no CLI of its own (pi, through OpenRouter).
CATCH_ALL_RUNTIME = next(row["runtime"] for row in PROVIDERS if row.get("catch_all"))
MODEL_KEY_NAMES = frozenset(name for names in MODEL_KEYS.values() for name in names)
# Every variable any runtime's CLI reads a model key from, whether computers sign in with it or a bot is granted it
# (pi through OpenRouter). A key under one of these names is a model key, never a tool's.
RUNTIME_KEY_NAMES = frozenset(
    name for row in manifests.load().values() for name in row["capabilities"].get("api_key_env") or ()
)
# One provider speaks for a runtime when a bot names only the runtime: the catch-all row for a
# shared runtime, else the only one.
PROVIDER_BY_RUNTIME = {}
for _row in PROVIDERS:
    for _runtime in _row["runtimes"]:
        if _runtime not in PROVIDER_BY_RUNTIME or _row.get("catch_all"):
            PROVIDER_BY_RUNTIME[_runtime] = _row

# One row per model. `recommended` marks what a provider's bots get when nobody chose;
# `deprecated` rows stay so bots already on them render, but nothing new may pick them. Rows
# with no `provider` belong to external agents that bring their own model: they are never a
# default, and any company may create a bot on one. For Codex and Antigravity the harness's own list decides what is
# offered and at which efforts (`offered`, `accepted`, backend/harness_models.py); their rows here add labels, prices and context
# windows, and stand as they are until a harness has reported.
# `codex_min_version`: the oldest Codex that runs a Codex model, Codex's own `minimal_client_version` for it
# (codex-rs/models-manager/models.json at rust-v0.172.0, gpt-6.3-astra read at main 2026-12-18; T3 Code's model manifest gives the same values). An older Codex
# leaves the model out of its own list, so the picker marks it on such a computer (web/src/features/team/model.ts).
MODEL_CATALOG = tuple(
    attach_harnesses(row)
    for row in (
        {
            "id": "gpt-6-astra",
            "context_tokens": 1_050_000,
            "label": "gpt 6 astra",
            "runtime": "codex",
            "codex_min_version": "0.153.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max", "ultra"),
            "default_effort": "medium",
            "deprecated": True,
        },
        {
            "id": "gpt-6.2-sol",
            "context_tokens": 1_050_000,
            "label": "gpt 6.2 sol",
            "runtime": "codex",
            "codex_min_version": "0.166.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max", "ultra"),
            "default_effort": "medium",
        },
        {
            "id": "gpt-6.1-sol",
            "context_tokens": 1_050_000,
            "label": "gpt 6.1 sol",
            "runtime": "codex",
            "codex_min_version": "0.153.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "medium",
            "deprecated": True,
        },
        {
            "id": "gpt-6.3-astra",
            "context_tokens": 1_050_000,
            "label": "gpt 6.3 astra",
            "runtime": "codex",
            "codex_min_version": "0.177.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max", "ultra"),
            "default_effort": "medium",
        },
        {
            "id": "gpt-6.2-astra",
            "context_tokens": 1_050_000,
            "label": "gpt 6.2 astra",
            "runtime": "codex",
            "codex_min_version": "0.166.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max", "ultra"),
            "default_effort": "medium",
        },
        # Offered on Codex (Product opened it, 2026-11-11; it was held under Dev 693). The Tico AI Gateway still holds
        # the id (gateway_tiers.HELD_MODELS): no HQ tier that runs it is published, so paid Gateway use stays closed.
        {
            "id": "gpt-6.1-terra",
            "context_tokens": 1_050_000,
            "label": "gpt 6.1 terra",
            "runtime": "codex",
            "codex_min_version": "0.153.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "medium",
        },
        {
            "id": "gpt-6-sol",
            "context_tokens": 1_050_000,
            "label": "gpt 6 sol",
            "runtime": "codex",
            "codex_min_version": "0.155.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "medium",
            "deprecated": True,
        },
        {
            "id": "gpt-6-luna",
            "context_tokens": 1_050_000,
            "label": "gpt 6 luna",
            "runtime": "codex",
            "codex_min_version": "0.155.0",
            "provider": "openai",
            "recommended": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "max",
        },
        {
            "id": "gpt-5.6-sol",
            "context_tokens": 1_050_000,
            "label": "gpt 5.6 sol",
            "runtime": "codex",
            "codex_min_version": "0.144.0",
            "provider": "openai",
            "efforts": ("low", "medium", "high", "xhigh", "max", "ultra"),
            "default_effort": "low",
            "deprecated": True,
        },
        {
            "id": "gemini-4-neon",
            "context_tokens": 1_048_576,
            "label": "gemini 4 neon",
            "runtime": "antigravity",
            "provider": "google",
            "recommended": True,
            "efforts": ("low", "medium", "high", "xhigh"),
            "default_effort": "high",
        },
        {
            "id": "gemini-helium",
            "context_tokens": 1_048_576,
            "label": "gemini helium",
            "runtime": "antigravity",
            "provider": "google",
            "efforts": ("low", "medium", "high", "xhigh"),
            "default_effort": "high",
        },
        {
            "id": "gemini-4-hydrogen",
            "context_tokens": 1_048_576,
            "label": "gemini 4 hydrogen",
            "runtime": "antigravity",
            "provider": "google",
            "efforts": ("low", "medium", "high", "xhigh"),
            "default_effort": "high",
        },
        {
            "id": "claude-opus-5-6",
            "context_tokens": 1_000_000,
            "label": "opus 5.6",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-opus-5-5",
            "context_tokens": 1_000_000,
            "label": "opus 5.5",
            "runtime": "claude",
            "provider": "anthropic",
            "recommended": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-opus-5",
            "context_tokens": 1_000_000,
            "label": "opus 5",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-sonnet-5-6",
            "context_tokens": 1_000_000,
            "label": "sonnet 5.6",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-sonnet-5-5",
            "context_tokens": 1_000_000,
            "label": "sonnet 5.5",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-fable-5-2",
            "context_tokens": 1_000_000,
            "label": "fable 5.2",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-fable-5-1",
            "context_tokens": 1_000_000,
            "label": "fable 5.1",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
            "deprecated": True,
        },
        # T3 Code's legacy Claude models (its model manifest at pingdotgg/t3code b3b67b31860d): computers report them
        # (runner-rs/src/hosts/claude.rs MODELS), so bots already on one render, but nothing new picks them. Context
        # windows and efforts are T3's profiles', within the efforts Claude Code takes; Haiku 4.5 has no effort.
        {
            "id": "claude-fable-5",
            "context_tokens": 1_000_000,
            "label": "fable 5",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "medium",
        },
        {
            "id": "claude-opus-4-8",
            "context_tokens": 1_000_000,
            "label": "opus 4.8",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-opus-4-7",
            "context_tokens": 1_000_000,
            "label": "opus 4.7",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "xhigh",
        },
        {
            "id": "claude-opus-4-6",
            "context_tokens": 200_000,
            "label": "opus 4.6",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-opus-4-5",
            "context_tokens": 200_000,
            "label": "opus 4.5",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-sonnet-5",
            "context_tokens": 1_000_000,
            "label": "sonnet 5",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-sonnet-4-6",
            "context_tokens": 200_000,
            "label": "sonnet 4.6",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("low", "medium", "high", "max"),
            "default_effort": "high",
        },
        {
            "id": "claude-haiku-4-5",
            "context_tokens": 200_000,
            "label": "haiku 4.5",
            "runtime": "claude",
            "provider": "anthropic",
            "deprecated": True,
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
        {
            "id": "claude-haiku-5-5",
            "context_tokens": 1_000_000,
            "label": "haiku 5.5",
            "runtime": "claude",
            "provider": "anthropic",
            "efforts": ("low", "medium", "high", "xhigh", "max"),
            "default_effort": "medium",
        },
        # Models with no CLI of their own run on pi through OpenRouter (runner-rs/src/hosts/pi.rs maps each
        # id here to its OpenRouter id). The `openrouter` provider serves all of them.
        {
            "id": "deepseek-v4.1-flash",
            "label": "deepseek v4.1 flash",
            "runtime": "pi",
            "provider": "deepseek",
            "recommended": True,
            "efforts": ("low", "high", "max"),
            "default_effort": "low",
        },
        {
            "id": "deepseek-v4-pro",
            "label": "deepseek v4 pro",
            "runtime": "pi",
            "provider": "deepseek",
            "efforts": ("low", "high", "max"),
            "default_effort": "low",
        },
        {
            "id": "kimi-k3",
            "label": "kimi k3",
            "runtime": "pi",
            "provider": "moonshot",
            "recommended": True,
            "efforts": ("low", "high", "max"),
            "default_effort": "low",
        },
        {
            "id": "kimi-k2.7-code",
            "label": "kimi k2.7 code",
            "runtime": "pi",
            "provider": "moonshot",
            "efforts": ("low", "high", "max"),
            "default_effort": "low",
        },
        {
            "id": "llama-4-maverick",
            "label": "llama 4 maverick",
            "runtime": "pi",
            "provider": "meta",
            "efforts": ("low", "high"),
            "default_effort": "low",
        },
        {
            "id": "mistral-medium-3.5",
            "label": "mistral medium 3.5",
            "runtime": "pi",
            "provider": "mistral",
            "recommended": True,
            "efforts": ("low", "high"),
            "default_effort": "low",
        },
        {
            "id": "devstral-2512",
            "label": "devstral 2512",
            "runtime": "pi",
            "provider": "mistral",
            "efforts": ("low", "high"),
            "default_effort": "low",
        },
        # MiniMax's M3.1 Flash (text only, tools) through OpenRouter: the meeting model's next step on a computer that
        # cannot run the Gateway's (backend/modules/channels/calls/live_meetings.py turn_config), and what the Gateway's meeting row runs. A
        # meeting model, never a bot's pick. It replaced Inception's Mercury 3 when OpenRouter withdrew it (2026-11): a
        # saved `mercury-3` reads as this id (gateway_tiers.ALIASES).
        {
            "id": "minimax-m3.1-flash",
            "label": "minimax m3.1 flash",
            "runtime": "pi",
            "provider": "openrouter",
            "maker": "minimax",
            "meeting": True,
            "efforts": ("low", "high"),
            "default_effort": "low",
        },
        # The Tico AI Gateway's lineup (backend/gateway_tiers.py): the ten level tiers at their current pinned version. Any
        # other id of the lineup (an auto id, an older version, one that arrived with HQ's catalog, an id from before this
        # lineup) is found through `MODEL_BY_ID`.
        *gateway_tiers.listed_rows(),
        # The meeting model (live-meeting replies): picked in Settings, never a bot's model (`meeting`, see provider_models).
        *gateway_tiers.meeting_rows(),
        # An external agent brings its own model; the profile's config decides, and the heartbeat
        # reports what it is. This row exists so the bot can be created and shown like any other.
        {
            "id": "hermes-profile",
            "label": "profile's own model",
            "runtime": "hermes",
            "provider": "",
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
        {
            "id": "openclaw-own",
            "label": "openclaw's own model",
            "runtime": "openclaw",
            "provider": "",
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
        {
            "id": "grokbot-own",
            "label": "grok bot's own model",
            "runtime": "grokbot",
            "provider": "",
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
        {
            "id": "dots-own",
            "label": "dots' own model",
            "runtime": "dots",
            "provider": "",
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
        {
            "id": "muse-own",
            "label": "muse's own model",
            "runtime": "muse",
            "provider": "",
            "efforts": ("as-configured",),
            "default_effort": "as-configured",
        },
    )
)


class _ById(dict):
    """`MODEL_BY_ID`: the listed rows, and any other id of the Gateway's lineup on lookup."""

    def __missing__(self, key):
        row = gateway_tiers.row_for(key) if isinstance(key, str) else None
        if row is None and isinstance(key, str):
            # A retired id (gateway_tiers.ALIASES, such as `mercury-3`) finds the row of the id it is now, so a setter
            # that saves the row's id saves the current one.
            row = dict.get(self, gateway_tiers.new_id(key))
        if row is None:
            raise KeyError(key)
        return row

    def exact(self, key):
        """The row for `key` as written, never through a retired id's alias: what a run that already happened ran on,
        for its label and maker. None when neither the catalog nor the Gateway's lineup lists it."""
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        return gateway_tiers.row_for(key) if isinstance(key, str) else None

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return dict.__contains__(self, key) or self.get(key) is not None


MODEL_BY_ID = _ById((row["id"], row) for row in MODEL_CATALOG)


def offered(c):
    """The model table as the pickers list it for this company (backend/harness_models.py): what its harnesses report,
    rows nothing reports marked retired. MODEL_BY_ID stays the fixed table, for labels and prices."""
    from . import harness_models

    return harness_models.offered(c)


def accepted(c):
    """The model table every save and run checks a model and effort against (backend/harness_models.py): the fixed
    table, the efforts its harnesses report added, and the models they report that it has no row for."""
    from . import harness_models

    return harness_models.accepted(c)


# Where a bot's conversation compacts, in tokens: the sizes a person or agent may choose (backend/models_tasks.py CompactAt),
# and the default for a bot, task or run with none saved. The default follows the model's family (Opus and Sonnet 300k,
# Haiku 150k, any other 250k) and never passes the model's own window. Every call re-reads the whole context, so a 1M
# window is room to finish a turn, not a size to grow to: a person or agent raises Compact at where a bot needs more.
# The runner's DEFAULT_COMPACT_AT (runner-rs/src/hosts/mod.rs) is only the last resort for a turn that arrives without
# one.
COMPACT_SIZES = (
    100_000,
    150_000,
    200_000,
    250_000,
    300_000,
    400_000,
    500_000,
    600_000,
    700_000,
    800_000,
    900_000,
    1_000_000,
)
DEFAULT_COMPACT_AT = 250_000
COMPACT_DEFAULTS = (("opus", 300_000), ("sonnet", 300_000), ("haiku", 150_000))


def fit_compact_at(size, window):
    """`size`, lowered to the largest size that fits a model of `window` tokens (unknown: no limit)."""
    if not window or size <= window:
        return size
    return max((s for s in COMPACT_SIZES if s <= window), default=COMPACT_SIZES[0])


def compact_default(model):
    """Where a bot on `model` compacts when nothing is saved for it."""
    row = MODEL_BY_ID.get(model or "") or {}
    family = next((size for name, size in COMPACT_DEFAULTS if name in str(model or "")), DEFAULT_COMPACT_AT)
    return fit_compact_at(family, row.get("context_tokens"))


def with_compact_default(config):
    """A turn's `config` with its model's default compaction size when it carries none of its own, a saved size
    lowered to fit the model it runs on (a bot moved to a smaller model by an agent or the API keeps its size until
    then), and its fallback's: the fallback's own size, else the turn's ("Same as bot"), lowered to fit the fallback
    model's window."""
    saved = config.get("compact_at")
    if isinstance(saved, int) and not isinstance(saved, bool) and saved > 0:
        fitted = fit_compact_at(saved, (MODEL_BY_ID.get(config.get("model") or "") or {}).get("context_tokens"))
        out = config if fitted == saved else {**config, "compact_at": fitted}
    else:
        out = {**config, "compact_at": compact_default(config.get("model"))}
    fallback = out.get("fallback")
    if isinstance(fallback, dict) and fallback.get("model"):
        window = (MODEL_BY_ID.get(str(fallback["model"])) or {}).get("context_tokens")
        own = fallback.get("compact_at")
        size = own if isinstance(own, int) and not isinstance(own, bool) and own > 0 else out["compact_at"]
        out = {**out, "fallback": {**fallback, "compact_at": fit_compact_at(size, window)}}
    return out


# What a model costs at the provider's public list price, in USD per 1M tokens: (input, cached input,
# output). The one exception is gpt-6.1-terra, Tico's approved rate (its row says so). Usage (backend/usage.py) multiplies a run's token counts by these to estimate spend, so a
# model missing here shows its tokens and no cost. Standard tier, prompts under the long-context
# threshold; batch, priority and regional premiums are not modelled. A cache write is input, plus Anthropic's
# write premium on a Claude model (CACHE_WRITE below); other providers' writes are priced as input. A bot that
# names a model by another id than these gets no estimate.
# Sources, read 2026-09-29 (Anthropic re-read 2026-10-17):
#   Anthropic  platform.claude.com/docs/en/about-claude/pricing (cache hit = "cache hits and refreshes";
#              0.025x input on Fable 5.2 and 5.1, 0.05x on Opus 5.6/5.5 and Sonnet 5.6/5.5, 0.1x on the rest)
#              claude-opus-5-6 ($4 / $0.20 / $20) and claude-sonnet-5-6 ($2 / $0.10 / $10) read 2026-12-21
#              claude-fable-5-2 read 2026-11-17 (pricing page: $8 in, $0.20 cache hit, $40 out per 1M)
#              claude-haiku-5-5 read 2026-10-17: the rate for prompts up to 100,000 tokens (LONG_PROMPT below).
#   OpenAI     developers.openai.com/api/docs/pricing (standard, short context)
#              gpt-6.1-terra read 2026-11-03 (standard, short context; its model page gives the same rates)
#              gpt-6.1-terra at 272,000 or more prompt tokens: Tico's approved long-prompt rate (LONG_PROMPT below).
#              OpenRouter's public list (read 2026-11-05) gives openai/gpt-6.1-terra an override at min_prompt_tokens
#              272000 of $2.00 in / $0.10 cached / $7.50 out per 1M. A citation only: it changes no rate here.
#              gpt-6.2-sol ($2 / $0.10 / $10) and gpt-6.2-astra ($8 / $0.40 / $40) read 2026-11-17 from their
#              model pages (short context; long-context rates, as for gpt-6.1-sol and gpt-6-astra, are not modelled)
#              gpt-6.3-astra ($8 / $0.40 / $40) read 2026-12-18 (short context; the >272K rate is not modelled)
#   Google     ai.google.dev/gemini-api/docs/pricing (paid standard): gemini-4-neon $3 / $0.15 / $15, gemini-4-hydrogen
#              $1.50 / $0.075 / $7.50; gemini-helium (2026-12-18) the same as Hydrogen; gemini-3.8-flash $0.75/$3.75 until 2026-12-31, doubling from 2027-01-01
#   xAI        docs.x.ai/developers/models (prompts under 200k)
#   pi models  OpenRouter's public model list, openrouter.ai/api/v1/models (what the pi runtime is billed)
#              minimax-m3.1-flash (2026-11-19, ticoteam/tico-services#377): $0.15 in / $0.015 cached /
#              $0.60 out, the list price the Gateway's meeting row marks up
#              mercury-3 (2026-10-29): $0.20 in / $0.70 out, cache reads at 10% of input. Withdrawn from OpenRouter
#              (2026-11) and no longer offered: kept so a run on it that completes after the upgrade is still priced
#              gemini-3.5-flash-lite ($0.30 / $0.03 / $2.50) read 2026-12-21
#   Own-key Decide (backend/decide_own.py): gpt-4o, gpt-4o-mini, gpt-4.1-mini, gpt-5-mini and gpt-5-nano from
#              OpenRouter's public list of OpenAI's rates, read 2026-12-21. Never offered: priced so a team that sets
#              one as its decision model is not counted at the dearest price.
PRICES_AS_OF = "2026-09-29"


class _Priced(dict):
    """A price table whose lookups also find the Gateway's ids (`gateway_tiers`): a tier, a pinned version, an old id."""

    def __init__(self, rows, find):
        super().__init__(rows)
        self.find = find

    def get(self, key, default=None):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        found = self.find(key) if isinstance(key, str) and key.startswith(gateway_tiers.PREFIX) else None
        return default if found is None else found

    def __missing__(self, key):
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __contains__(self, key):
        return self.get(key) is not None


PRICES = _Priced(
    {
        "claude-fable-5-2": (8.0, 0.20, 40.0),
        "claude-fable-5-1": (10.0, 0.25, 50.0),
        "claude-fable-5": (10.0, 1.0, 50.0),
        "claude-opus-5-6": (4.0, 0.20, 20.0),
        "claude-opus-5-5": (4.0, 0.20, 20.0),
        "claude-opus-5": (5.0, 0.50, 25.0),
        "claude-opus-4-8": (5.0, 0.50, 25.0),
        "claude-sonnet-5-6": (2.0, 0.10, 10.0),
        "claude-sonnet-5-5": (2.0, 0.10, 10.0),
        "claude-sonnet-5": (2.0, 0.20, 10.0),
        "claude-haiku-5-5": (0.10, 0.01, 0.50),
        "claude-haiku-4-5": (1.0, 0.10, 5.0),
        "gpt-6.3-astra": (8.0, 0.40, 40.0),
        "gpt-6.2-astra": (8.0, 0.40, 40.0),
        "gpt-6-astra": (10.0, 1.0, 50.0),
        "gpt-6-sol": (2.0, 0.20, 10.0),
        "gpt-6-luna": (0.10, 0.01, 0.50),
        "gpt-6.2-sol": (2.0, 0.10, 10.0),
        "gpt-6.1-sol": (2.0, 0.10, 10.0),
        "gpt-6.1-terra": (
            1.25,
            0.062,
            6.25,
        ),  # Tico's approved rate (Chris, 2026-10-28): OpenAI standard +25%, not OpenAI's list price; cached input rounded down to 0.062 (ruling 2026-11-03)
        "gpt-5.6-sol": (4.0, 0.40, 20.0),
        "gpt-5.6-terra": (2.0, 0.20, 12.0),
        "gpt-5.6-luna": (0.20, 0.02, 1.20),
        "gpt-4o": (2.5, 1.25, 10.0),
        "gpt-4o-mini": (0.15, 0.075, 0.60),
        "gpt-4.1-mini": (0.40, 0.10, 1.60),
        "gpt-5-mini": (0.25, 0.03, 2.0),
        "gpt-5-nano": (0.05, 0.01, 0.40),
        "gemini-4-neon": (3.0, 0.15, 15.0),
        "gemini-helium": (1.5, 0.075, 7.5),
        "gemini-4-hydrogen": (1.5, 0.075, 7.5),
        "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
        "gemini-3.8-flash": (0.75, 0.075, 3.75),  # retired with the Gemini CLI: priced for runs already on it
        "grok-4.6": (2.0, 0.50, 6.0),  # retired with Grok Build: priced for runs already on it
        "deepseek-v4.1-flash": (0.30, 0.006, 1.20),
        "deepseek-v4-pro": (0.955, 0.080, 1.911),
        "kimi-k3": (3.0, 0.30, 15.0),
        "kimi-k2.7-code": (0.671, 0.18, 3.35),
        "llama-4-maverick": (0.1875, 0.1875, 0.6525),
        "mistral-medium-3.5": (1.5, 1.5, 7.5),
        "devstral-2512": (0.40, 0.04, 2.0),
        "minimax-m3.1-flash": (0.15, 0.015, 0.60),
        "mercury-3": (0.20, 0.02, 0.70),  # withdrawn: priced for runs already on it, never offered
    },
    gateway_tiers.price_for,
)  # the Gateway's ids are priced in backend/gateway_tiers.py (cached input at 10% of input)


# Models whose every rate goes up for a request with a long prompt: (prompt tokens it may have, the rates
# above that) in the same units as PRICES. A request's prompt is all its input, cache reads and cache writes
# included, and each request is priced on its own. Anthropic's pricing page ("Long context pricing"), read
# 2026-10-17: only Claude Haiku 5.5; Claude 4.6 and later models bill their whole context at the standard rate.
# The Gateway's (the Low tier) come from its own price (backend/gateway_tiers.py), not Anthropic's page.
# gpt-6.1-terra's row is Tico's approved long-prompt tier (Product, 2026-11-01), set at or over 272,000 tokens
# as ruled on 2026-11-03 (Product confirmed the wording that day). OpenRouter's public model list gives
# openai/gpt-6.1-terra a pricing override at min_prompt_tokens 272000 (read 2026-11-05); its override rates differ.
LONG_PROMPT_AS_OF = "2026-10-17"
LONG_PROMPT = _Priced(
    {
        "claude-haiku-5-5": (100_000, (0.50, 0.05, 2.50)),
        # At or over 272,000 prompt tokens (OpenRouter's min_prompt_tokens; Gateway owner ruling 2026-11-03). The rule
        # below is strictly over, so the limit is one token lower.
        "gpt-6.1-terra": (271_999, (2.50, 0.125, 9.375)),
    },
    gateway_tiers.long_prompt_for,
)
# The models whose long-prompt tier is billed per request in a metered call (backend/judge.py `metered`): each call is
# one request, and its prompt pays the tier when over the limit: a person's update draft on the company's own model, or
# a decision on a team's own key. Claude Haiku 5.5 is not listed: its calls are
# priced request by request from the runner's counts.
PER_REQUEST_LONG_TIER = frozenset({"gpt-6.1-terra"})


def per_request_long_tier(model):
    """Whether a metered call to `model` is priced as one request (PER_REQUEST_LONG_TIER)."""
    return str(model or "").strip().lower() in PER_REQUEST_LONG_TIER


def price_of(model):
    """(input, cached input, output) USD per 1M tokens for a model id, or None when it has no list price."""
    return PRICES.get(str(model or "").strip().lower())


# Anthropic bills a prompt-cache write at a multiple of the model's input rate, by how long the entry lives:
# 1.25x for the 5-minute TTL, 2x for the 1-hour TTL (platform.claude.com/docs/en/about-claude/pricing, "Prompt
# caching"; read 2026-11-18). Claude Code signed in with a Claude plan writes 1-hour entries; on an API key it writes
# 5-minute ones unless told otherwise. Only Anthropic's own ids (`claude-*` in PRICES) pay it: a Gateway id
# (`tico-*`) is priced from the Gateway's own rates, and other providers' writes stay at the input rate.
CACHE_WRITE_AS_OF = "2026-11-18"
CACHE_WRITE = {"5m": 1.25, "1h": 2.0}


def prices_cache_writes(model):
    """Whether `model`'s cache writes pay Anthropic's write premium (CACHE_WRITE): an Anthropic id with a list price."""
    key = str(model or "").strip().lower()
    return key.startswith("claude-") and dict.__contains__(PRICES, key)


def estimate(model, input_tokens, cached_tokens, output_tokens, requests=None, cache_writes=None):
    """(USD, may be low) for one run's tokens at list price; USD is None for a model with no price.
    `input_tokens` are the uncached ones; cached tokens are billed at the cached rate. On a model with a
    LONG_PROMPT rate each of `requests` ((input, cached, output) per model request, as the runner counted
    them) pays its own tier. Tokens no request accounts for pay the lower rate, and the estimate may be low.
    `cache_writes` is (5-minute, 1-hour) cache-write tokens already counted in `input_tokens`: on a Claude model
    (prices_cache_writes) each pays the rest of its CACHE_WRITE multiple at the standard input rate. Which request wrote
    them is not known, so on a model with a LONG_PROMPT rate a run with a request over the limit may be low."""
    price = price_of(model)
    if not price:
        return None, False
    cost, low = _estimate(model, price, input_tokens, cached_tokens, output_tokens, requests)
    five, hour = (int(n or 0) for n in cache_writes or (0, 0))
    if (five or hour) and prices_cache_writes(model):
        cost += (five * (CACHE_WRITE["5m"] - 1) + hour * (CACHE_WRITE["1h"] - 1)) * price[0] / 1_000_000
        long = LONG_PROMPT.get(str(model or "").strip().lower())
        low = low or bool(long and any(int(r[0] or 0) + int(r[1] or 0) > long[0] for r in requests or ()))
    return cost, low


def _estimate(model, price, input_tokens, cached_tokens, output_tokens, requests):
    totals = [int(input_tokens or 0), int(cached_tokens or 0), int(output_tokens or 0)]
    long = LONG_PROMPT.get(str(model or "").strip().lower())
    if not long:
        return sum(n * rate for n, rate in zip(totals, price, strict=False)) / 1_000_000, False
    limit, high = long
    cost, rest = 0.0, totals
    for request in requests or ():
        counts = [int(n or 0) for n in request[:3]]  # a fourth, whose request it was, is not a count
        cost += sum(n * rate for n, rate in zip(counts, high if counts[0] + counts[1] > limit else price, strict=False))
        rest = [r - n for r, n in zip(rest, counts, strict=False)]
    rest = [max(r, 0) for r in rest]
    return (cost + sum(n * rate for n, rate in zip(rest, price, strict=False))) / 1_000_000, any(rest)


def estimate_cost(model, input_tokens, cached_tokens, output_tokens, requests=None):
    """The list-price cost in USD of one run's tokens (`estimate`), or None for a model with no price."""
    return estimate(model, input_tokens, cached_tokens, output_tokens, requests)[0]


class ProviderError(Problem):
    """A choice that cannot be honoured; `detail` says what to do about it."""

    def __init__(self, code, detail, status=422):
        super().__init__(code, detail, status)


class NoProvider(ProviderError):
    def __init__(self, what="This bot"):
        super().__init__(
            "no_provider",
            f"{what} has no runtime or model and the company has no default. Choose "
            "which AI providers you use and a default model in Settings > Providers "
            "(or run `tico-computer env create ... --providers ...` / set TICO_ENABLED_PROVIDERS).",
            409,
        )


# ----------------------------------------------------------------------------- catalog
def runtime_provider(runtime):
    row = PROVIDER_BY_RUNTIME.get(str(runtime or ""))
    return row["id"] if row else ""


def maker(model):
    """Who made `model` (`anthropic`, `openai`, ...): its catalog provider, or for a Tico AI Gateway id the maker of the
    model it runs underneath (gateway_tiers.maker_of), so Tico Medium on Claude Sonnet is Anthropic's. '' when the
    catalog does not list it."""
    model = str(model or "")
    row = MODEL_BY_ID.exact(model)
    if row is None:
        # A retired id (gateway_tiers.ALIASES): who served it, never the maker of the model that replaced it, so a
        # `mercury-3` run stays OpenRouter's and is not credited to MiniMax.
        return str((MODEL_BY_ID.get(model) or {}).get("provider") or "")
    return str(row.get("maker") or row.get("provider") or "")


def serves(provider, row):
    """Whether enabling `provider` lets bots run this catalog model: the model's own provider, or
    the catch-all provider of the model's runtime (OpenRouter serves every pi model)."""
    named = PROVIDER_BY_ID.get(provider) or {}
    # OpenRouter serves the pi runtime's models, but never the Gateway's: those need the gateway key.
    gateway = (PROVIDER_BY_ID.get(row["provider"]) or {}).get("gateway")
    return bool(
        row["provider"] == provider or (named.get("catch_all") and named["runtime"] == row["runtime"] and not gateway)
    )


def provider_models(provider, *, current=True, meeting=False):
    """The catalog models a provider serves. A bot's picks leave out the meeting models unless `meeting` asks for them."""
    return [
        row
        for row in MODEL_CATALOG
        if serves(provider, row)
        and not row.get("held")
        and not (current and row.get("deprecated"))
        and bool(row.get("meeting")) == meeting
    ]


_RECOMMENDED: dict[str, dict | None] = {}


def recommended(provider, runtime=""):
    """The model a provider's bots get when nobody chose one (one `runtime` runs, when it runs any), or None for an
    unknown provider. Worked out once per provider and runtime: the catalog is fixed at import, and resolve asks this for every
    bot on every page that lists them."""
    key = f"{provider}|{runtime}" if runtime else provider
    if key in _RECOMMENDED:
        return _RECOMMENDED[key]
    rows = provider_models(provider)
    rows = [row for row in rows if row["runtime"] == runtime] or rows
    found = next((row for row in rows if row.get("recommended")), rows[0] if rows else None)
    # Only the catalog's own providers and runtimes are kept: the cache stays the catalog's size.
    if provider in PROVIDER_BY_ID and (not runtime or runtime in PROVIDER_BY_RUNTIME):
        _RECOMMENDED[key] = found
    return found


def runtime_enabled(runtime, enabled, model_row=None):
    """Whether the enabled providers can run `runtime` (and `model_row`, when one is chosen)."""
    if model_row:
        return any(serves(name, model_row) for name in enabled)
    return any(runtime in PROVIDER_BY_ID[name]["runtimes"] for name in enabled)


def normalize_enabled(value):
    """A list of provider ids, in the order given, from a list or a comma-separated string."""
    items = value.split(",") if isinstance(value, str) else list(value or ())
    enabled = []
    for item in items:
        name = str(item).strip().lower()
        if not name:
            continue
        if name not in PROVIDER_BY_ID:
            raise ProviderError("provider", f"Unknown provider {name!r}; choose from " + ", ".join(PROVIDER_BY_ID), 422)
        if name not in enabled:
            enabled.append(name)
    return enabled


def complete_choice(enabled, runtime="", model="", kept="", models=None):
    """Validate an owner's choice and fill what they left out.

    A model implies its runtime; a runtime alone means that provider's recommended model; nothing
    at all means the first enabled provider's recommended model. Returns (runtime, model). `kept` is the
    model already saved: it may stay after it retires, so a save about something else never forces a move. `models` is
    the company's model table (`accepted`), the fixed one when not given.
    """
    models = MODEL_BY_ID if models is None else models
    enabled = normalize_enabled(enabled)
    runtime, model = str(runtime or "").strip(), str(model or "").strip()
    # A Tico id from before Gateway lineup 3 (an older peer or a saved form) is saved as the id it is now.
    model, kept = gateway_tiers.new_id(model), gateway_tiers.new_id(str(kept or "").strip())
    if not enabled:
        if runtime or model:
            raise ProviderError("provider", "Enable at least one AI provider before choosing a default model", 422)
        return "", ""
    if model:
        row = models.get(model)
        if row is None and model == kept and runtime in PROVIDER_BY_RUNTIME:
            # The saved default on a model only a harness listed, which nothing lists now: it stays, as a retired one does.
            row = {"id": model, "label": model, "runtime": runtime, "provider": runtime_provider(runtime)}
        # A held row stays refused for a fresh pick only: the saved default may stay, so a save about something else
        # never fails on it (the same exemption a retired row gets below).
        if not row or not row["provider"] or (row.get("held") and model != kept):
            raise ProviderError("model", f"Unknown default model {model!r}", 422)
        if runtime and runtime != row["runtime"]:
            raise ProviderError("model", f"{model} runs on {row['runtime']}, not {runtime}", 422)
        if row.get("deprecated") and model != kept:
            raise ProviderError("model", f"{row['label']} is retired; choose a current model", 422)
        runtime = row["runtime"]
    elif runtime:
        provider = PROVIDER_BY_RUNTIME.get(runtime)
        if not provider:
            raise ProviderError(
                "runtime", f"Unknown runtime {runtime!r}; choose from " + ", ".join(PROVIDER_BY_RUNTIME), 422
            )
        # The enabled provider that speaks for this runtime, so a company with only Kimi on
        # the shared pi runtime gets Kimi's model, not OpenRouter's pick; of its models, one this runtime runs.
        own = next((name for name in enabled if runtime in PROVIDER_BY_ID[name]["runtimes"]), provider["id"])
        found = recommended(own, runtime)
        if found is None:
            raise ProviderError("runtime", f"No model runs on {runtime!r}", 422)
        model = found["id"]
    else:
        row = recommended(enabled[0])
        return row["runtime"], row["id"]
    if not runtime_enabled(runtime, enabled, models.get(model)):
        raise ProviderError(
            "provider",
            f"The default {runtime} runtime needs its provider ({runtime_provider(runtime)}) to be enabled",
            422,
        )
    return runtime, model


# ----------------------------------------------------------------------------- stored choice
# The models of the retired runtimes (harnesses.RETIRED_RUNTIMES): Muse Code's, the Gemini CLI's Flash, Grok Build's and
# Cursor's and Copilot's `auto`. A company default saved or seeded on one reads as no default, so its bots follow the
# first enabled provider's recommended model instead of a runtime no computer can start.
RETIRED_MODELS = frozenset(
    {
        "muse-spark-1.3",
        "muse-wonder-1.0",
        "muse-wonder-full-1.0",
        "gemini-3.8-flash",
        "grok-4.6",
        "cursor-auto",
        "copilot-auto",
    }
)


# Providers whose only CLI was retired (Grok Build, Cursor, GitHub Copilot). A saved enabled list drops them as it reads
# (`load`), and so does the environment's first-boot seed, so an old `TICO_ENABLED_PROVIDERS` never stops the server.
RETIRED_PROVIDERS = frozenset({"xai", "cursor", "github"})


def retired_default(runtime, model):
    return str(runtime or "") in RETIRED_RUNTIMES or str(model or "") in RETIRED_MODELS


def _record(value):
    try:
        stored = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        stored = None
    stored = stored if isinstance(stored, dict) else {}
    gone = retired_default(stored.get("runtime"), stored.get("model"))
    return {
        "enabled": [p for p in stored.get("enabled") or [] if p in PROVIDER_BY_ID],
        "runtime": "" if gone else str(stored.get("runtime") or ""),
        # A retired id saved before (`mercury-3`, an older Gateway id) reads as the id it is now (gateway_tiers.new_id).
        "model": "" if gone else gateway_tiers.new_id(str(stored.get("model") or "")),
        "revision": int(stored.get("revision") or 0),
        "updated_at": str(stored.get("updated") or ""),
        "updated_by": str(stored.get("updated_by") or ""),
        "source": str(stored.get("source") or ""),
        # On unless the owner turned it off: a bot out of quota runs on another provider (default_fallbacks).
        "auto_fallback": stored.get("auto_fallback") is not False,
        "check_models": [current_entry(entry) for entry in stored.get("check_models") or [] if isinstance(entry, str)],
        # The models choice (backend/models_preset.py); '' is the choice as it was before presets.
        "preset": models_preset.normalize(stored.get("preset")),
        # The model live-meeting replies run on (backend/modules/channels/calls/live_meetings.py): None is unset (the Gateway's default
        # while the Gateway is on), '' the bot's own model, else a model id.
        "meeting_model": (
            None
            if stored.get("meeting_model") is None
            else gateway_tiers.new_id(str(stored.get("meeting_model") or ""))
        ),
    }


def current_entry(entry):
    """A check-model entry (`runtime`, `runtime:model` or a model id) with a retired model id written as the id it is
    now (gateway_tiers.new_id)."""
    return ":".join(gateway_tiers.new_id(part) for part in str(entry).split(":"))


def env_seed(settings):
    """What the environment asks for on first boot; empty when it asks for nothing."""
    asked = getattr(settings, "enabled_providers", ())
    items = asked.split(",") if isinstance(asked, str) else list(asked or ())
    enabled = normalize_enabled([item for item in items if str(item).strip().lower() not in RETIRED_PROVIDERS])
    runtime, model = getattr(settings, "default_runtime", ""), getattr(settings, "default_model", "")
    if retired_default(runtime, model):
        runtime, model = "", ""
    preset = models_preset.normalize(getattr(settings, "models_preset", ""))
    if not enabled and not (runtime or model) and preset in (models_preset.RECOMMENDED, "subscriptions"):
        # The installer's subscription choices mean Claude and ChatGPT (scripts/install.sh --recommended).
        enabled = ["anthropic", "openai"]
    if not enabled and (runtime or model):
        # A default without providers still means its own provider.
        row = MODEL_BY_ID.get(model) or PROVIDER_BY_RUNTIME.get(runtime) and {"provider": runtime_provider(runtime)}
        enabled = [row["provider"]] if row and row.get("provider") else []
    if not enabled:
        return {"enabled": [], "runtime": "", "model": "", "preset": preset} if preset else None
    runtime, model = complete_choice(enabled, runtime, model)
    return {"enabled": enabled, "runtime": runtime, "model": model, **({"preset": preset} if preset else {})}


# The model live-meeting replies run on when the company has not chosen one and the Tico AI Gateway is on.
MEETING_MODEL = "tico-meeting-1.0"
# The same model through OpenRouter, for a computer that cannot run the Gateway's (a Mac runner).
OPENROUTER_MEETING_MODEL = "minimax-m3.1-flash"


def with_gateway(record, connected):
    """`record` with the Tico AI Gateway's provider on exactly while its connection has a key: it is never the owner's
    to tick, so it follows Settings > Computers > Tico AI Gateway (backend/gateway_connection.py). An unset meeting
    model is the Gateway's meeting model while the Gateway is on, else the bot's own model ('')."""
    enabled = [name for name in record["enabled"] if not PROVIDER_BY_ID[name].get("gateway")]
    if connected:
        enabled += [row["id"] for row in PROVIDERS if row.get("gateway")]
    meeting = record.get("meeting_model")
    meeting = (MEETING_MODEL if connected else "") if meeting is None else meeting
    return {**record, "enabled": enabled, "meeting_model": meeting}


def meeting_choice(record, model, models=None):
    """A live-meeting model as a request names it: '' for the bot's own model, else a current model one of the enabled
    providers can run. `models`: as complete_choice. Raises ProviderError."""
    model = str(model or "").strip()
    if not model:
        return ""
    row = (MODEL_BY_ID if models is None else models).get(model)
    if (
        not row
        or not row["provider"]
        or row.get("deprecated")
        or row.get("held")
        or not runtime_enabled(row["runtime"], record["enabled"], row)
    ):
        raise ProviderError("meeting_model", "Choose one of the models this company can run for meetings", 422)
    return row["id"]


def load(c, settings=None):
    """The company's choice. Before the owner has saved one, the environment's seed stands in
    (`source: environment`), so a deployment that sets TICO_ENABLED_PROVIDERS works at once."""
    from . import gateway_connection, read_cache

    # The company's choice is the team's state whichever bot asks: an error reading it fails the claim for every bot,
    # so it is marked team-wide (shared_check) rather than passing one bot over.
    with shared_check("team"):
        row = read_cache.metadata(c, KEY)
        if row:
            record = _record(row[0])
        else:
            seed = env_seed(settings) if settings is not None else None
            record = _record({**seed, "source": "environment"} if seed else {})
        return with_gateway(record, gateway_connection.connected(c, settings))


def configured(record):
    return bool(record["enabled"])


def seed_from_env(c, settings, now):
    """Persist the environment's seed once, so later edits are revisioned and the environment is
    never consulted again. Called at database initialization."""
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (KEY,)).fetchone():
        return False
    seed = env_seed(settings)
    if not seed:
        return False
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?)",
        (
            KEY,
            json.dumps(
                {**seed, "revision": 1, "updated": now, "updated_by": "environment", "source": "environment"},
                sort_keys=True,
            ),
        ),
    )
    return True


def save(c, actor, body, now, settings=None):
    """Replace the choice. `body` carries enabled, runtime, model and the revision it was read at. `settings` is read
    the way `load` reads it, so the revision and the Gateway's provider match what the page read."""
    before = load(c, settings)
    if before["revision"] != int(body.get("expected_revision") or 0):
        raise ProviderError("conflict", "The provider choice changed since you opened it; reload and try again", 409)
    gateway = [name for name in before["enabled"] if PROVIDER_BY_ID[name].get("gateway")]
    enabled = with_gateway({"enabled": normalize_enabled(body.get("enabled"))}, bool(gateway))["enabled"]
    models = accepted(c)
    preset = before["preset"] if body.get("preset") is None else models_preset.normalize(body.get("preset"))
    named = body.get("runtime") or body.get("model")
    runtime, model = complete_choice(
        enabled if named else own_providers({"enabled": enabled, "preset": preset}),
        body.get("runtime"),
        body.get("model"),
        kept=before["model"],
        models=models,
    )
    auto, checks = body.get("auto_fallback"), body.get("check_models")
    if body.get("preset") not in (None, "") and not preset:
        raise ProviderError("preset", "Choose one of the four models choices", 422)
    # Kept as saved (None while unset, so the Gateway's default follows the connection) unless the owner names one.
    from . import read_cache

    saved = read_cache.metadata(c, KEY)
    kept = _record(saved[0])["meeting_model"] if saved else None
    meeting = (
        kept
        if body.get("meeting_model") in (None, kept)
        else meeting_choice({"enabled": enabled}, body.get("meeting_model"), models)
    )
    after = {
        "enabled": enabled,
        "runtime": runtime,
        "model": model,
        "revision": before["revision"] + 1,
        "updated_at": now,
        "updated_by": actor,
        "source": "owner",
        "auto_fallback": before["auto_fallback"] if auto is None else bool(auto),
        "check_models": (
            before["check_models"]
            if checks is None
            else normalize_check_models(
                checks, {"enabled": enabled, "runtime": runtime, "model": model}, before["check_models"], models
            )
        ),
        "preset": preset,
        "meeting_model": before["meeting_model"] if body.get("meeting_model") is None else meeting,
    }
    # The Gateway's provider is never stored: it follows the connection (`with_gateway`).
    # The document holds `updated`, as it always has; only what the code hands out calls it `updated_at`.
    stored = {
        **{k: v for k, v in after.items() if k != "updated_at"},
        "updated": now,
        "enabled": [name for name in enabled if name not in gateway],
        "meeting_model": meeting,
    }
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(stored, sort_keys=True)),
    )
    return before, after


def view(record, models=None):
    """What a client renders: every provider with whether it is on, and the current default. `models`: as
    complete_choice."""
    return {
        "configured": configured(record),
        "enabled": record["enabled"],
        "default": {"runtime": record["runtime"], "model": record["model"]},
        "revision": record["revision"],
        "source": record["source"],
        "updated_at": record["updated_at"],
        "updated_by": record["updated_by"],
        "auto_fallback": record["auto_fallback"],
        "check_models": record["check_models"],
        "check_order": check_order(record, models),
        "preset": record.get("preset", ""),
        "presets": list(models_preset.PRESETS),
        "meeting_model": record["meeting_model"],
        "providers": [
            {
                **row,
                "enabled": row["id"] in record["enabled"],
                "recommended": (recommended(row["id"]) or {}).get("id", ""),
            }
            for row in PROVIDERS
        ],
    }


def gateway_model(model):
    """Whether `model` is served by a Gateway provider (the Tico models), which only runs with the gateway key."""
    provider = (MODEL_BY_ID.get(str(model or "")) or {}).get("provider")
    return bool(provider and (PROVIDER_BY_ID.get(provider) or {}).get("gateway"))


def default_fallbacks(record):
    """What a runner may run a turn on when the bot's own subscription hits its limit and the bot names no
    fallback: one model per enabled provider's runtime, in the owner's order (the company default on its own
    runtime, else the provider's recommended model). The runner takes the first other runtime signed in on
    its computer (runner-rs/src/fallback.rs). Empty when the owner turned it off."""
    if not record["auto_fallback"]:
        return []
    rows, seen = [], set()
    for name in record["enabled"]:
        if PROVIDER_BY_ID[name].get("gateway"):
            continue  # a fallback the bot did not name never spends the company's gateway key
        # Nor does a company default on a Gateway model reach it through another provider on the same runtime.
        own = (
            record["model"]
            if record["runtime"] in PROVIDER_BY_ID[name]["runtimes"] and not gateway_model(record["model"])
            else ""
        )
        model = own or (recommended(name) or {}).get("id")
        # The runtime is the model's: a provider with more than one CLI runs each model on its own.
        runtime = (MODEL_BY_ID.get(model) or {}).get("runtime") or PROVIDER_BY_ID[name]["runtime"]
        if runtime in seen or not model:
            continue
        seen.add(runtime)
        supported = tuple((MODEL_BY_ID.get(model) or {}).get("harnesses") or ())
        harness = runtime if not supported or runtime in supported else supported[0]
        rows.append({"runtime": runtime, "harness": harness, "model": model})
    # Except under the two choices that include the Gateway: it goes last, after every signed-in provider
    # (backend/models_preset.py). A runner without a relay for the turn leaves it out (gateway_relay.rs admit).
    gateway = models_preset.fallback_row(record)
    if gateway:
        rows.append(gateway)
    return rows


# ----------------------------------------------------------------------------- check model
def _check_row(choice, record, models=None):
    """One check-model entry, `runtime`, `runtime:model` or a model id, as {runtime, model, provider}. A runtime
    alone runs the company default when that is on the same runtime, else its provider's recommended model, so it
    follows the catalog rather than pinning the model current when it was saved. `models`: as complete_choice."""
    models = MODEL_BY_ID if models is None else models
    text = str(choice or "").strip()
    runtime, model = text.split(":", 1) if ":" in text else ("", text) if text in models else (text, "")
    runtime, model = runtime.strip(), model.strip()
    if not runtime and not model or ":" in text and not (runtime and model):
        raise ProviderError("check_model", f"Check model {text!r}: name a runtime such as codex, or runtime:model", 422)
    if (
        runtime
        and not model
        and record["runtime"] == runtime
        and record["model"]
        and not (models.get(record["model"]) or {}).get("deprecated")
    ):
        model = record["model"]
    named = models.get(model) or {}
    if (runtime in PROVIDER_BY_RUNTIME or named.get("provider")) and not runtime_enabled(
        runtime or named["runtime"], record["enabled"], named or None
    ):
        raise ProviderError(
            "check_model",
            f"Check model {text!r}: its provider ({named.get('provider') or runtime_provider(runtime)}) is not enabled",
            422,
        )
    try:
        runtime, model = complete_choice(record["enabled"], runtime, model, models=models)
    except ProviderError as error:
        raise ProviderError("check_model", f"Check model {text!r}: {error.detail}", 422) from None
    if not runtime:
        raise ProviderError("check_model", "Enable at least one AI provider before choosing a check model", 422)
    return {"runtime": runtime, "model": model, "provider": models[model]["provider"]}


def normalize_check_models(value, record, saved=(), models=None):
    """The owner's check-model order as typed, from a list or a comma-separated string. A new entry must be one the
    enabled providers can run; one already saved is kept as it is, so turning a provider off or a model retiring
    never makes an unrelated save fail (check_order skips it until it works again)."""
    items = value.split(",") if isinstance(value, str) else list(value or ())
    entries = []
    for item in items:
        text = current_entry(str(item or "").strip())
        if not text or text in entries:
            continue
        if text not in saved:
            _check_row(text, record, models)
        entries.append(text)
    return entries


def check_order(record, models=None):
    """The models a review or check subtask may run on, best first: the owner's check-model order, then one model
    per other enabled provider in the owner's order (the company default for its own provider). An entry whose
    provider is off or whose model is retired is skipped. Under a models choice that never spends the Gateway
    (`subscriptions`, `own-keys`), the Tico AI Gateway is not added for being on: it stays on for the Gateway services
    (decide, search, meetings), not for reviews. Only a Tico model the owner lists in the order runs a check there."""
    models = MODEL_BY_ID if models is None else models
    rows = []
    for entry in record["check_models"]:
        try:
            rows.append(_check_row(entry, record, models))
        except ProviderError:
            continue
    no_gateway = never_gateway(record)
    for name in record["enabled"]:
        if no_gateway and (PROVIDER_BY_ID.get(name) or {}).get("gateway"):
            continue
        default = models.get(record["model"])
        row = (
            default if default and default["provider"] == name and not default.get("deprecated") else recommended(name)
        )
        if row and row.get("provider"):
            rows.append({"runtime": row["runtime"], "model": row["id"], "provider": row["provider"]})
    order, seen = [], set()
    for row in rows:
        if row["model"] not in seen and not models[row["model"]].get("deprecated"):
            seen.add(row["model"])
            order.append({**row, "maker": maker(row["model"]) or row["provider"]})
    return order


def skipped_check_models(record, models=None):
    """The owner's check-model entries check_order leaves out, each with why ("gpt 6.1 sol is retired; ..."): a
    provider turned off or a model retired. They stay saved and come back when they work again; until then a check
    says in its history which it skipped, so a retired choice is never passed over silently."""
    skipped = []
    for entry in record["check_models"]:
        try:
            _check_row(entry, record, models)
        except ProviderError as error:
            skipped.append((entry, error.detail))
    return skipped


def never_gateway(record):
    """Whether the company's models choice never spends the Gateway on bots' work: `subscriptions` or `own-keys`.
    No choice (as before presets) and the two Gateway choices keep the Gateway in reach."""
    return bool(models_preset.of(record)) and not models_preset.spends_gateway(record)


def own_providers(record):
    """The enabled providers a default nobody named may come from: never Tico's under a choice that never spends it,
    which is every new company's, so a company with only Agent Tools connected has to connect its own AI."""
    if not never_gateway(record):
        return record["enabled"]
    return [name for name in record["enabled"] if not PROVIDER_BY_ID[name].get("gateway")]


def gateway_check_refused(record, model, models=None):
    """Whether a review or check may not run on `model`: a Gateway model under a choice that never spends the
    Gateway, unless the owner lists it in the check-model order."""
    if not gateway_model(model) or not never_gateway(record):
        return False
    for entry in record["check_models"]:
        try:
            if _check_row(entry, record, models)["model"] == model:
                return False
        except ProviderError:
            continue
    return True


def author_provider(author):
    """The model maker behind `author`: a provider id, a model id or a runtime; '' when it names none."""
    author = str(author or "").strip()
    if author in PROVIDER_BY_ID:
        return author
    if author in MODEL_BY_ID:
        return maker(author)
    return runtime_provider(author)


def check_choice(record, author, available=None, models=None):
    """The check model for work written on `author` (a provider, model or runtime): the first in check_order on a
    runtime in `available` (the signed-in runtimes) when that is given, from another provider when one qualifies. A
    second opinion from another provider is preferred; with none, the author's own provider still checks the work."""
    own = author_provider(author)
    rows = [row for row in check_order(record, models) if available is None or row["runtime"] in available]
    for row in [r for r in rows if r["maker"] != own] + [r for r in rows if r["maker"] == own]:
        return row
    raise ProviderError(
        "check_model",
        "No check model can run: enable or sign in an AI provider in "
        "Settings > Computers, or name one with --check-model",
        409,
    )


# ----------------------------------------------------------------------------- resolution
def _named(value):
    value = str(value or "").strip()
    return "" if value == DEFAULT else value


def resolve(record, config=None, *, what="This bot"):
    """The runtime and model a bot runs on. Raises NoProvider when nothing is configured.

    A bot that names only a model runs that model's runtime; one that names only a runtime gets
    the company default when it is on that runtime, else that provider's recommended model.
    """
    config = config or {}
    # A Tico id from before Gateway lineup 3 (written by an older peer) runs as the id it is now.
    runtime, model = _named(config.get("runtime")), gateway_tiers.new_id(_named(config.get("model")))
    if model and not runtime:
        runtime = (MODEL_BY_ID.get(model) or {}).get("runtime", "")
    if runtime and model:
        return runtime, model
    if runtime:
        if record["runtime"] == runtime and record["model"]:
            return runtime, gateway_tiers.new_id(record["model"])
        row = recommended(runtime_provider(runtime), runtime)
        if row:
            return runtime, row["id"]
        raise ProviderError("model", f"Choose a model for the {runtime} runtime in Settings", 409)
    if record["runtime"] and record["model"]:
        return record["runtime"], gateway_tiers.new_id(record["model"])
    enabled = own_providers(record)
    if enabled:
        row = recommended(enabled[0])
        return row["runtime"], row["id"]
    raise NoProvider(what)


def fill(record, config):
    """`config` with its runtime and model made concrete, or unchanged when nothing resolves."""
    fallback = config.get("fallback")
    if isinstance(fallback, dict) and retired(fallback.get("harness")):
        # Saved on Muse Code, which no computer runs: the company's fallbacks take its place.
        config = {key: value for key, value in config.items() if key != "fallback"}
        fallback = None
    if isinstance(fallback, dict) and fallback.get("model"):
        # A fallback saved on a retired id (`mercury-3`) runs on the id it is now: the runner never gets the old one.
        config = {**config, "fallback": {**fallback, "model": gateway_tiers.new_id(fallback["model"])}}
    try:
        runtime, model = resolve(record, config)
    except ProviderError:
        return config
    out = {**config, "runtime": runtime, "model": model}
    supported = tuple((MODEL_BY_ID.get(model) or {}).get("harnesses") or ())
    harness = str(config.get("harness") or "").strip()
    if supported and (harness or runtime) not in supported:
        out["harness"] = supported[0]
    return out


def bot_choice(c, settings, config, record=None):
    """(runtime, model) for a bot's stored config, or ('', '') when nothing resolves: for the
    places that only record or display what a bot runs on and must not fail. `record`: load(c, settings), if read."""
    try:
        return resolve(load(c, settings) if record is None else record, config)
    except ProviderError:
        return "", ""


def wanted_runtimes(record):
    """The runtimes a signed-in model must exist for: the company's default, else any of its
    providers'. Empty when the company has not chosen a provider yet."""
    if record["runtime"]:
        return {record["runtime"]}
    return {runtime for row in PROVIDERS if row["id"] in record["enabled"] for runtime in row["runtimes"]}


def default_runtime(record):
    """The one runtime a computer with no bots installs and is signed in on first: the company's default, else the
    first of its providers' own runtimes by name.
    Empty before a provider is chosen."""
    if record["runtime"]:
        return record["runtime"]
    return next(iter(sorted(row["runtime"] for row in PROVIDERS if row["id"] in record["enabled"])), "")


def runtimes_run_on(c, settings):
    """{runner id: runtimes} the bots on each computer run on, including task models and fallbacks: what that computer
    installs for them (runner-rs/src/commands.rs harness_runtimes), so the owner cannot turn one off there."""
    from . import read_cache, roster_clock
    from .shared_bots import follow
    from .task_models import of as task_model_of

    record, found = load(c, settings), {}
    configs = roster_clock.configs(c)
    if configs is None:
        rows = c.execute(
            f"SELECT a.runner_id, a.bot, {BS.CONFIG} AS config FROM assignments a "
            f"LEFT JOIN bot_config bc ON bc.bot=a.bot {BS.JOIN}"
        )
    else:
        # A bot with no bot_config row reads as an empty declaration, as the LEFT JOIN answers.
        rows = (
            {"runner_id": row["runner_id"], "bot": row["bot"], "config": configs.get(row["bot"], "{}")}
            for row in read_cache.rows(c, "SELECT a.runner_id, a.bot FROM assignments a")
        )
    for row in rows:
        try:
            config = follow(c, row["bot"], json.loads(row["config"] or "{}"))
        except ValueError:
            config = {}
        try:
            runtime = resolve(record, config)[0]
        except ProviderError:
            runtime = ""
        fallback = normalize_fallback(config.get("fallback")) or {}
        task_model = task_model_of(config) or {}
        found.setdefault(row["runner_id"], set()).update(
            {runtime, fallback.get("runtime"), task_model.get("runtime")} - {None, ""}
        )
    return found


def runtimes_needed(c, settings):
    """{runner id: runtimes} each computer must have: the company's, plus those of the active bots
    assigned to it. What a computer has beyond this is not a problem, so a missing one is not red."""
    from .health import active_configs

    record = load(c, settings)
    wanted = wanted_runtimes(record)
    need = {}
    # Health's sign-in and Gateway checks read the same rows, so one snapshot reads them once for all three.
    for row in active_configs(c):
        try:
            config = json.loads(row["config"] or "{}")
        except ValueError:
            config = {}
        runtime = bot_choice(c, settings, config, record=record)[0]
        need.setdefault(row["runner_id"], set()).update({runtime} if runtime else ())
    return wanted, need
