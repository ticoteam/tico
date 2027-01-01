"""Built-in bots from the catalog, for the Rust runner (runner-rs/src/product_files.rs), which ships no templates:
`python -m runner_support --config <path> catalog` reads one JSON request on stdin and prints one JSON answer on stdout.

    {"bots": [{"bot": "botops", "entry": {...assignment row...}, "path": "...", "action": "bootstrap" | "refresh"}]}

`bootstrap` sets a bot without a repository up from its template (BotSetup.bootstrap: never over history GitHub holds);
`refresh` brings a bot made from a template up to this release's template (BotSetup.refresh_from_template); the
request's `release` is the release the runner was built for. The answer is {bot: {"materialized", "problem"}} or
{bot: {"changed": [...], "kept": [...], "missing": ""}}. Log lines go to stderr. Imports no bot-turn engine."""

import contextlib
import json
import os
import sys
import time
from pathlib import Path

from clients.tico import APIError
from . import credential_socket, git_credentials, isolation
from .outage import log

# What a turn calls the company, the application, and the assistant when the server is older
# than GET /api/v2/config. Tico is the product's own name, which is the honest fallback for an
# installation that has not been given one.
DEFAULT_NAMES = {
    "company_name": "the company",
    "app_name": "Tico",
    "assistant_name": "Assistant",
    "assistant_bot": "assistant",
}
# The bots the runner sets up from the catalog itself, and the template each one comes from.
# Everybody else is Agent Ops's to create in a turn (`tico bot create`); Agent Ops cannot create itself,
# and the assistant is who the person talks to, so neither can wait for a bot that does not exist.
BOOTSTRAP_TEMPLATES = {
    "assistant": "assistant",
    "botops": "agent-ops",  # Agent Ops keeps its first id
    "librarian": "librarian",
}
PUBLIC_SLUGS = {"botops": "agent-ops"}  # a built-in whose id is not its slug: Agent Ops keeps its first id
OLD_NAMES = {"botops": "agent-ops"}  # the server names it so to a computer it cannot tell is new (#4863)
FETCH_RETRY_S = 120  # how long a repository that could not be cloned is left before the next try


def _current(named, cards):
    """A template this release's catalog has under another name, by that name."""
    return OLD_NAMES.get(named, named) if named not in cards else named


class BotSetup:
    """The built-in bot set-up a computer does itself (`python -m runner_support catalog`, for the Rust runner). Needs `config`,
    `client` and, for github_access without an entry, `assignments_seen`."""

    # This installation's names, read from the server on the first turn. A class default so a Runner built
    # with __new__ (`doctor`, tests) has one as well.
    _names = None

    def names(self):
        """This installation's own names, read from the server once and kept.

        A bot is its company's employee, not the product: every name a turn reads has to come
        from the environment it belongs to. A server without this endpoint, or one that cannot
        be reached yet, keeps the product defaults and is asked again on the next turn.
        """
        if self._names:
            return self._names
        try:
            config = self.client.get("config")
            names = {key: str(config.get(key) or "").strip() or default for key, default in DEFAULT_NAMES.items()}
        except Exception:
            # An older server, an unreachable one, or a preflight Runner with no client: never
            # fail a turn over a display name, and ask again rather than caching the fallback.
            return dict(DEFAULT_NAMES)
        self._names = names
        return names

    def onboarding(self):
        """What the person answered while picking their bots, read with this machine's credential.

        Never cached: onboarding is answered once, but it is answered after the runner is already
        registered, so the record a bot is set up from has to be the current one. A server without
        the endpoint, or one that cannot be reached, is an empty record — the bootstrap bots are
        still set up, with the installation's names and no company page worth reading yet.
        """
        try:
            record = self.client.get("setup")
        except Exception:
            return {}
        return record if isinstance(record, dict) else {}

    def bootstrap_template(self, bot, config, cards):
        """The catalog template the runner may set this bot up from itself, or "".

        Onboarding puts the chosen template in the bot's server-side config. The runner materializes
        a card that says `bootstrap: true`, and a starter bot that first run created (its config says
        `materialize: true`, which only onboarding writes): those are set up the moment they are
        placed, not on first use. A registration made before the catalog existed carries no template,
        so the assistant and Agent Ops are recognized by their own slugs as well. A starter bot whose template this
        release retired is set up from the catalog's base files (`catalog.BASE`), so it never waits for a repository
        nothing will build.
        """
        from clients.catalog import BASE

        named = _current(str((config or {}).get("template") or ""), cards)
        if named:
            card = cards.get(named) or {}
            materialize = (config or {}).get("materialize") is True
            if not card and materialize:
                return BASE
            return named if card.get("bootstrap") or (card and materialize) else ""
        template = BOOTSTRAP_TEMPLATES.get(bot, "")
        return template if template in cards else ""

    def history_on_github(self, bot, entry):
        """`present`, `empty` or `unknown` for the bot's GitHub repository (`git_credentials.remote_history`), or
        `none` when the server names no repository. An unknown answer is remembered for FETCH_RETRY_S."""
        repository = str((entry or {}).get("repository") or "")
        if not repository:
            return "none"
        notes = self.__dict__.setdefault("history_notes", {})
        key = (repository, (entry or {}).get("generation"))
        last = notes.get(bot)
        if last and last[0] == key and time.monotonic() - last[1] < FETCH_RETRY_S:
            return last[2]
        env, problem = self.github_access(bot, entry)
        state, detail = git_credentials.remote_history(repository, env) if env is not None else ("unknown", problem)
        if state == "unknown":
            notes[bot] = (key, time.monotonic(), state)
            if not last or last[2] != state:
                log(f"Tico runner: {bot}: could not tell whether {repository} holds its history ({detail})")
        else:
            notes.pop(bot, None)
        return state

    def github_access(self, bot, entry=None):
        """(environment, problem) for talking to this bot's GitHub repository. The environment carries the
        bot's scoped token, or is the machine's own when no GitHub App is connected; the problem is a plain
        sentence naming why the repository cannot be reached (the server's own words for a repository that is
        not on GitHub yet) and then the environment is None."""
        entry = entry or next((row for row in getattr(self, "assignments_seen", ()) if row["bot"] == bot), None)
        try:
            body = {"bot": bot}
            if not self.__dict__.get("github_token_legacy_purpose", False):
                body["purpose"] = "git"  # checkout work is not a new 45-minute turn
            try:
                granted = git_credentials.hub_token(self.client, body)
            except APIError as exc:
                if "purpose" not in body or not credential_socket._server_rejects_token_purpose(exc):
                    raise
                self.github_token_legacy_purpose = True
                granted = git_credentials.hub_token(self.client, {"bot": bot})
        except APIError as exc:
            problem = git_credentials.token_problem(exc, str((entry or {}).get("repository") or ""))[:400]
            return None, problem
        except Exception as exc:
            return None, f"the server did not answer ({type(exc).__name__})"
        env = dict(os.environ)
        if granted.get("configured") and granted.get("token"):
            env.update(git_credentials.environment(granted["token"]))
            if granted.get("repository"):
                env[git_credentials.REPOSITORY_KEY] = str(granted["repository"])
        return env, ""

    def bootstrap(self, bot, config, path, entry=None):
        """Set a bootstrap bot, or a starter bot first run created, up from the catalog. Returns (note, problem).

        Called from readiness, so a fresh installation is a working assistant and a working
        Agent Ops without anyone copying a folder. An existing repository is never touched, and a
        failure is a problem string on the readiness row rather than an exception: a bot that
        cannot be set up must show as not ready, not stop the machine reporting the others.
        """
        from clients import catalog

        try:
            cards = {row["template"]: row for row in catalog.cards()}
            template = self.bootstrap_template(bot, config, cards)
        except Exception as exc:
            return "", f"Could not read the bot catalog: {type(exc).__name__}: {exc}"[:500]
        if not template:
            return "", ""
        # A template is only a bot's first copy. When GitHub already holds the bot's history (it ran on another
        # computer, or is being moved here), that history is cloned instead (`fetch_repository`): a fresh template
        # copy would run without the bot's memory and could never be published over it. A bot placed before
        # (generation above 1) whose repository cannot be checked waits for the clone rather than starting afresh.
        history = self.history_on_github(bot, entry)
        if history == "present" or (history == "unknown" and int((entry or {}).get("generation") or 0) > 1):
            return "", ""
        try:
            record = self.onboarding()
            chosen = (record.get("selected") or {}).get(bot) or {}
            display_name = (config or {}).get("display_name") or chosen.get("display_name")
            instructions = (config or {}).get("instructions") or chosen.get("instructions")
            if template == catalog.BASE and not instructions:
                # The base files have no AGENTS.md: the bot's own name and description are its first instructions.
                about = str((config or {}).get("description") or (entry or {}).get("description") or "").strip()
                instructions = f"# {display_name or bot}\n\n{about}".rstrip() + "\n"
            catalog.materialize(
                template,
                PUBLIC_SLUGS.get(bot, bot),  # the manifest names the bot by its slug; the folder stays its id's
                Path(self.config["projects_dir"]),
                self.names(),
                record.get("answers") or {},
                display_name=display_name,
                instructions=instructions,
                # The folder the runner works in: a bot made with a UUID id keeps its first slug's.
                folder=Path(path).name or None,
            )
        except Exception as exc:
            return "", (f"Setting {bot} up from the {template} catalog template failed: {type(exc).__name__}: {exc}")[
                :500
            ]
        isolation.chown(path, recursive=True)  # made by the supervisor; the bot user works in it
        log(f"Tico runner: {bot} materialized from the {template} catalog template at {path}")
        return f"materialized from catalog: {template}", ""

    def refresh_template(self, bot, config, cards):
        """(the template a bot follows, the template its config names that the catalog no longer has). A registration
        made before the catalog existed carries no template: the built-in bots are recognized by their own slugs."""
        named = _current(str((config or {}).get("template") or ""), cards)
        if named == "_base":
            return "", ""  # A custom role from setup has no catalog card to refresh.
        if named:
            return (named, "") if named in cards else ("", named)
        template = BOOTSTRAP_TEMPLATES.get(bot, "")
        return (template if template in cards else ""), ""

    def refresh_from_template(self, bot, config, path, release=""):
        """Bring a bot made from a template up to this release's template in `path` (clients/catalog.py refresh), and
        report it to the server, which records it and moves the bot's `template_version` (backend/template_refresh.py).
        Also `python -m runner_support catalog`, for the Rust runner. Returns {"changed": paths written or removed,
        "kept": paths kept because they were changed, "missing": a template that no longer exists}. A failure is a log
        line: it never stops another bot's refresh or the turn."""
        answer = {"changed": [], "kept": [], "missing": ""}
        config = config or {}
        if config.get("shared_from"):
            return answer  # a copy works in its original's repository, which follows the template there
        try:
            from clients import catalog

            template, missing = self.refresh_template(bot, config, {row["template"]: row for row in catalog.cards()})
            if missing:
                answer["missing"] = missing
                if config.get("template_missing") != missing:
                    log(
                        f"Tico runner: {bot} names the {missing} template, which this release does not have; left as it is"
                    )
                    self.report_refresh(bot, {"template": missing, "missing": True})
                return answer
            if not template:
                return answer
            done = catalog.refresh(
                template,
                path,
                self.names(),
                display_name=config.get("display_name"),
                instructions=config.get("instructions"),
                version=release,
            )
        except Exception as exc:
            log(f"Tico runner: could not refresh {bot} from its template: {exc}")
            return answer
        answer["changed"] = [*done["added"], *done["updated"], *done["removed"]]
        answer["kept"] = done["kept"]
        if answer["changed"]:
            isolation.chown(path, recursive=True)
            count = len(answer["changed"])
            log(f"Tico runner: {bot} took {count} updated file{'s' if count != 1 else ''} from the {template} template")
        if answer["kept"]:
            log(f"Tico runner: {bot} kept {', '.join(answer['kept'])}: changed since the {template} template gave them")
        version, before = (release if catalog.is_release(release) else ""), str(config.get("template_version") or "")
        # A bot whose files came from a newer release (it ran on an updated computer) keeps that release's.
        moved = version and before != version and not catalog.newer(before, version)
        if moved or answer["changed"] or answer["kept"] or config.get("template_missing"):
            self.report_refresh(
                bot, {"template": template, "to_version": version, **{k: v[:500] for k, v in done.items() if v}}
            )
        return answer

    def report_refresh(self, bot, body):
        """The refresh, for the bot's record. An older server, or one that cannot be reached, is a log line: the files
        are refreshed either way, and a version still unmoved is reported again after the next start."""
        try:
            self.client.post(f"bots/{bot}/template/refresh", body)
        except (APIError, OSError, ValueError) as exc:
            log(f"Tico runner: could not report {bot}'s template refresh ({type(exc).__name__})")


def handle(config, client, request):
    service = BotSetup()
    service.config = config
    service.client = client
    items = [item for item in request.get("bots") or [] if isinstance(item, dict) and item.get("bot")]
    service.assignments_seen = [item.get("entry") or {} for item in items]
    answer = {}
    for item in items:
        bot, entry, path = str(item["bot"]), item.get("entry") or {}, Path(str(item.get("path") or ""))
        if item.get("action") == "bootstrap":
            note, problem = service.bootstrap(bot, entry.get("config"), path, entry)
            answer[bot] = {"materialized": note, "problem": problem}
        else:
            answer[bot] = service.refresh_from_template(
                bot, entry.get("config"), path, str(request.get("release") or "")
            )
    return answer


def main(config, client, stdin=None, stdout=None):
    request = json.loads((stdin or sys.stdin).read() or "{}")
    with contextlib.redirect_stdout(sys.stderr):
        answer = handle(config, client, request)
    print(json.dumps(answer), file=stdout or sys.stdout, flush=True)
