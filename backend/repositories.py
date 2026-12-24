"""Team repository selection, bot grants and computer base-clone access."""

import base64
import json
import time
import threading
import logging
import sqlite3
import uuid
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, cast

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import api_routing
from . import hubdb as H
from . import outbound_lane
from . import read_cache
from .auth import validate_identity
from .store import Problem
from . import bot_settings as BS
from .api_contract import KEYLESS, api_v2, error
from .deps import Injected

if TYPE_CHECKING:
    from .auth import Auth
    from .execution import Execution
    from .github_app import GitHubApp

SETTINGS = 'repos_new_bot_default'
# What New agents get gives a new bot: their own repo, or All repos in use with read or with write.
NEW_BOT_ACCESS = {
    'own': {'repo_access_mode': 'own'},
    'read': {'repo_access_mode': 'all', 'repo_all_access': 'read'},
    'all': {'repo_access_mode': 'all', 'repo_all_access': 'write'},
}
# {bot: [owner/name, ...]}: write grants an Owner or admin let start and manage workflow runs (Actions: write).
WORKFLOWS = 'repository-workflow-grants'
# {bot: [owner/name, ...]}: write grants an Owner or admin let edit workflow files (Workflows: write).
WORKFLOW_EDITS = 'repository-workflow-edit-grants'
# Each per-grant opt-in an Owner or admin sets on a write grant: its grant flag, where it is stored, what it is called
# in a refusal, and the key its `stopped` entry uses.
FLAGS = (
    ('run_workflows', WORKFLOWS, 'Running workflows', 'run workflows', 'workflows_stopped'),
    ('edit_workflows', WORKFLOW_EDITS, 'Editing workflow files', 'edit workflow files', 'workflow_edits_stopped'),
)
STORED = {flag: key for flag, key, *_ in FLAGS}
STARTED = {flag: key.replace('_stopped', '_started') for flag, *_, key in FLAGS}
# The same opt-ins on All ticked repos, per repository, kept apart from the chosen grants' so each mode keeps its own
# (as a switch to own keeps the chosen rows): {bot: [owner/name, ...]}. They apply while All ticked repos is Write.
ALL_STORED = {flag: key + ':all' for flag, key in STORED.items()}


def metadata(c, key):
    row = read_cache.metadata(c, key)
    try:
        value = json.loads(row[0]) if row else {}
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def computer_repositories(c):
    """{runner_id: repositories status} for every computer, once per read snapshot.

    Health / `/computers` (`computer_details`) and Operations used to look up
    `computer-repositories:<id>` once per machine. Missing keys stay absent so
    callers keep the historical default of \"unknown\".
    """
    values = read_cache.cache(c)
    key = "repositories.computer_repositories"
    if values is not None and key in values:
        return values[key]
    out = {}
    prefix = "computer-repositories:"
    # A key range, not LIKE (case-insensitive, so it cannot use the primary key): ';' sorts right after ':'.
    for row in c.execute(
        "SELECT key, value FROM registry_metadata WHERE key>=? AND key<?", (prefix, prefix[:-1] + ";")
    ):
        rid = row["key"][len(prefix) :]
        try:
            value = json.loads(row["value"] or "{}")
        except ValueError:
            continue
        if isinstance(value, dict) and "repositories" in value:
            out[rid] = value["repositories"]
    if values is not None:
        values[key] = out
    return out


def save_metadata(c, key, value):
    c.execute(
        'INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, json.dumps(value)),
    )


def release_cleared_overrides(c):
    """Hand rows whose Settings command was cleared before a clear released them back to their tico.json /
    conductor.json: they kept setup_source 'settings' with no command, so every sync skipped them. A save can no longer
    make such a row, so this runs on every start and only ever matches rows from before."""
    c.execute(
        "UPDATE repositories SET setup_command=NULL,setup_source=NULL WHERE setup_source='settings' "
        "AND TRIM(COALESCE(setup_command,''),' '||char(9)||char(10)||char(13))=''"
    )


def unreachable(c):
    marks = metadata(c, 'repositories-confirmed-missing')
    return {
        name
        for name, stamp in marks.items()
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and time.time() - stamp < 300
    }


def reachable(c, names):
    marks = metadata(c, 'repositories-confirmed-missing')
    changed = False
    for name in names:
        if name.lower() in marks:
            marks.pop(name.lower())
            changed = True
        row = c.execute('SELECT reachable FROM repositories WHERE full_name=? COLLATE NOCASE', (name,)).fetchone()
        if row is not None and row['reachable'] != 1:
            c.execute('UPDATE repositories SET reachable=1 WHERE full_name=? COLLATE NOCASE', (name,))
            changed = True
    if changed:
        save_metadata(c, 'repositories-confirmed-missing', marks)
    return changed


def mark_reachable(store, names):
    """Persist only a changed reachability state; routine token minting often finds no change."""
    names = list(names)
    if not names:
        return False
    with store.read() as c:
        marks = metadata(c, 'repositories-confirmed-missing')
        needs_write = any(name.lower() in marks for name in names)
        if not needs_write:
            for part in H.chunks(names, 500):
                placeholders = ','.join('?' * len(part))
                if c.execute(
                    f'SELECT 1 FROM repositories WHERE full_name IN ({placeholders}) AND reachable IS NOT 1 LIMIT 1',
                    part,
                ).fetchone():
                    needs_write = True
                    break
    if not needs_write:
        return False
    with store.transaction() as c:
        return reachable(c, names)


# A bot's own repository on GitHub is its history's backup: the bot works from its checkout on its computer either way.
# Tico uses a repository as a bot's own only when this company may: the App reaches it, and nothing says another
# company made it. These remember what GitHub told us.
SELECTION = 'installation-selection'  # {"selection": "all" | "selected"}: what the App is installed on
SEEN_IDS = 'repositories-seen-github-ids'  # {GitHub id: when}: ids a row held before another repository took its name
CREATED_ON_GITHUB = 'repositories-created'  # {owner/name lowercased: GitHub's created_at}, from the listing
MADE = 'bot-repositories-made'  # {owner/name lowercased: when}: bot repositories this company's App created
CHOSEN = 'bot-repositories-chosen'  # {owner/name lowercased: when}: a person pointed a bot at it
TAKEN = 'bot-repositories-taken'  # {owner/name lowercased: when}: GitHub already had it when Tico went to create it
ASKED = 'bot-repositories-asked'  # {owner/name lowercased: epoch seconds}: when Tico first asked GitHub to create it
# Why a bot's repository is not used: the App is on chosen repositories only and not this one; or another company has it.
CHOSEN_ONLY, NOT_OURS = 'chosen_only', 'not_ours'
HOME_WORDS = {
    CHOSEN_ONLY: 'Agent history is not backed up to GitHub: the App is installed on chosen repositories only',
    NOT_OURS: "Agent history is not backed up to GitHub: a repository with the agent's name was already there, "
    'made by someone else, so Tico leaves it alone',
}
# GitHub's clock and ours may differ a little, and a person may make a repository just before the bot.
MADE_BEFORE_SLACK = 600


def note_repository(c, key, repository):
    """Remember `repository` under `key` (MADE, CHOSEN or TAKEN). Made or chosen clears an earlier taken mark."""
    name = str(repository or '').strip().lower()
    if '/' not in name:
        return
    marks = metadata(c, key)
    marks[name] = H.now()
    save_metadata(c, key, marks)
    if key in (MADE, CHOSEN):
        taken = metadata(c, TAKEN)
        if taken.pop(name, None) is not None:
            save_metadata(c, TAKEN, taken)
    asked = metadata(c, ASKED)  # the ask is settled either way
    if asked.pop(name, None) is not None:
        save_metadata(c, ASKED, asked)


def note_asked(c, repository):
    """Remember when Tico first asked GitHub to create `repository`, until it is made or found taken. A create whose
    answer was lost is told from someone else's repository by it (GitHubApp._existing)."""
    name = str(repository or '').strip().lower()
    asked = metadata(c, ASKED)
    if name not in asked:
        asked[name] = time.time()
        save_metadata(c, ASKED, asked)


def _owner(c, default_owner=''):
    """The owner a bare bot repo name is under: the App's organization, else the configured one."""
    try:
        row = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    except sqlite3.OperationalError:
        row = None
    return (row['org'] if row else '') or default_owner


def note_chosen(c, repo, default_owner=''):
    """A person pointed a bot at `repo` (a stored bot repo: name, owner/name or URL): Tico uses it from now on,
    even if someone else made it (home)."""
    from .github_app import repo_of

    note_repository(c, CHOSEN, repo_of(repo, _owner(c, default_owner)))


def note_named(c, repo, defaults, default_owner=''):
    """A bot is made with `repo`. When it is not one of the names Tico gives a bot unasked (`defaults`, such as
    `bot-<slug>`, which a form fills in by itself), someone named it, so it is chosen, as Settings > Agents records a
    repository a person sets there. A default name is not: one GitHub had before the bot may be another company's
    (Homes)."""
    from .github_app import repo_of

    owner = _owner(c, default_owner)
    name = str(repo_of(repo, owner) or '').lower()
    if '/' in name and name not in {str(repo_of(d, owner) or '').lower() for d in defaults if d}:
        note_repository(c, CHOSEN, name)


def made_here(c, repository):
    name = str(repository or '').lower()
    return name in metadata(c, MADE) or name in metadata(c, CHOSEN)


def selection(c):
    """'all', 'selected', or '' when GitHub has not said yet."""
    return str(metadata(c, SELECTION).get('selection') or '')


def save_selection(c, value):
    if value in ('all', 'selected') and selection(c) != value:
        save_metadata(c, SELECTION, {'selection': value})


class Homes:
    """Why Tico does not use a repository as a bot's own on GitHub (`why`), or "" when it does. What it reads, it
    reads once for every bot asked about, so a page or an assignment list costs the same however many bots it has.

    CHOSEN_ONLY: the App is installed on chosen repositories and this is not one of them. The bot keeps working from
    its computer; nothing is fetched from or pushed to GitHub for it until a person adds the repository to the App.
    NOT_OURS: another company made it. Tico's own create found the name taken, or GitHub made it before the bot
    existed. A repository this company's App made, or one a person pointed the bot at, is always its own."""

    def __init__(self, c):
        read_cache.prime_metadata(c, (SELECTION, MADE, CHOSEN, TAKEN, CREATED_ON_GITHUB))
        self.c, self.selection = c, selection(c)
        self.ours = {**metadata(c, MADE), **metadata(c, CHOSEN)}
        self.taken, self.created = metadata(c, TAKEN), metadata(c, CREATED_ON_GITHUB)
        self.reach = self.born = None

    def why(self, bot, repository):
        name = str(repository or '').strip().lower()
        if '/' not in name:
            return ''
        if self.selection == 'selected':
            if self.reach is None:
                self.reach = {
                    r[0].lower() for r in self.c.execute('SELECT full_name FROM repositories WHERE reachable=1')
                }
            if name not in self.reach:
                return CHOSEN_ONLY
        if name in self.ours:
            return ''
        if name in self.taken:
            return NOT_OURS
        made = H.parse_ts(self.created.get(name))
        if not made:
            return ''
        if self.born is None:
            self.born = {r[0]: r[1] for r in self.c.execute('SELECT id,created_at FROM bots')}
        born = H.parse_ts(self.born.get(bot))
        return NOT_OURS if born and (born - made).total_seconds() > MADE_BEFORE_SLACK else ''


def bot_home(c, bot, repository):
    """Homes.why for one bot (id) whose own repository `repository` is: the bot's age is its own."""
    return Homes(c).why(bot, repository)


# A bot that moved here from another server is a new bot with an old repository: GitHub made `emp-<slug>` months
# before the bot existed here, so Homes reads it as another company's and the bot commits on its computer only (TIDY,
# Nov 13-18). A move names its old server (`moved_from` on POST /api/v2/bots), which records the repository as chosen;
# `heal` gives the bots moved before that their repositories back, and `claim` is a person's one tap for the rest.
CLAIMED = 'bot.repository_claimed'  # the audit row of either, with the repository and who or what claimed it
BOT_REPOSITORIES = (
    "SELECT b.id, b.slug, b.state, b.created_at, bc.repo, s.folder FROM bots b JOIN bot_config bc ON bc.bot=b.id "
    "LEFT JOIN bot_settings s ON s.bot_id=b.id WHERE b.state<>'archived' AND coalesce(s.shared_from,'')='' "
    "AND trim(coalesce(bc.repo,''))<>'' ORDER BY b.id"
)


def own_repositories(c, org):
    """{owner/name lowercased: [bot row, ...]}: each repository a bot here has as its own. A branch is left out (its
    row repeats its original's repository); two bots on one name is a list of two."""
    from .github_app import repo_of

    out = {}
    for row in c.execute(BOT_REPOSITORIES):
        name = str(repo_of(row['repo'], org) or '').lower()
        if name:
            out.setdefault(name, []).append(row)
    return out


def is_bot_repository(c, name, org):
    """Whether this repository is some bot's own: writing to it edits that bot's instructions."""
    from .github_app import repo_of

    row = c.execute('SELECT bot_repo FROM repositories WHERE full_name=?', (name,)).fetchone()
    return (
        name.split('/')[-1].lower().startswith('bot-')
        or bool(row and row['bot_repo'])
        or any(str(repo_of(r[0], org) or '').lower() == name.lower() for r in c.execute('SELECT repo FROM bot_config'))
    )


def _managed(c, auth, who, org):
    """The bot repositories (lowercased) whose every bot this person manages."""
    return {
        name for name, bots in own_repositories(c, org).items() if all(auth.bot_manager(c, who, b['id']) for b in bots)
    }


def _terms(c, auth, who, org):
    """`set_access`'s terms for this caller: Agent Ops in its own run, the Owner and an admin choose any repository on
    the team list; a person let in as the bot's manager (`Auth.gives_access`) only what `team_list=False` leaves."""
    if who.role == 'bot' or auth.bot_admin(who):
        return {'team_list': True, 'owner': who.role == 'owner'}
    return {'team_list': False, 'managed': _managed(c, auth, who, org)}


def owner_gives(c, auth, who, bot, name, org):
    """Whether whoever manages `bot` may give it this repository (`Auth.gives_access`): one in use, and no other bot's
    own unless they manage that bot too. Nor where giving it brings back a kept Run workflows or Edit workflow files."""
    if not auth.gives_access(c, who, bot):
        return False
    repo = c.execute('SELECT enabled FROM repositories WHERE full_name=?', (name,)).fetchone()
    if not repo or not repo['enabled']:
        return False
    if is_bot_repository(c, name, org) and name.lower() not in _managed(c, auth, who, org):
        return False
    held = access(c, bot, org)
    if held['mode'] == 'chosen':
        return True
    kept = [r for r in held['chosen'] if r['full_name'].lower() == name.lower()]
    if held['mode'] == 'all' and held['all_access'] == 'write':
        kept += held['all_repos']
    return not any(r.get(flag) for r in kept for flag in STORED)


def _names_of(c, bots):
    """{bot id: names Tico gives its repository unasked}: `bot-`/`emp-` with its slug, its id or a slug it was renamed
    from (as the backfill 20261117210532 reads them), and its checkout's folder."""
    renamed = {}
    if bots:
        marks = ','.join('?' * len(bots))
        for target, was in c.execute(
            "SELECT target, json_extract(detail,'$.from') FROM events WHERE action='bot.renamed' "
            f"AND target IN ({marks}) AND json_valid(detail)",
            [b['id'] for b in bots],
        ):
            if was:
                renamed.setdefault(target, set()).add(str(was))
    out = {}
    for b in bots:
        names = {str(b['slug'] or ''), str(b['id'])} | renamed.get(b['id'], set())
        out[b['id']] = {(prefix + n).lower() for n in names if n for prefix in ('bot-', 'emp-')} | (
            {str(b['folder']).lower()} if b['folder'] else set()
        )
    return out


def _claimed(c, actor, bot, name, how):
    note_repository(c, CHOSEN, name)
    H.event(c, actor, CLAIMED, bot, {'repository': name, 'how': how})


def heal(c, org, listed):
    """Give a moved bot back its repository, from what the repository listing (`listed`: {owner/name lowercased:
    GitHub's row}) and this company's own records say, without a person. A repository Homes leaves out as another
    company's (NOT_OURS) is recorded as chosen when every one of these holds:

    - it is in the App's organization and the App reaches it (it is listed);
    - its name is one Tico gives this bot unasked (`bot-`/`emp-` with its slug, id or a former slug, or its folder),
      never a product repository's;
    - the bot's own record names it in full (`owner/name` or a GitHub URL), which Tico never writes by itself: the Add
      bot form fills in a bare `bot-<slug>`, creation a bare folder. A person or their agent set this bot up with that
      repository (a move recreates bots this way);
    - no other bot here has it as its own;
    - the bot is on here (a paused or planned copy may be the stand-in for one still running somewhere else);
    - GitHub has had no push to it since the bot was made here. Tico gave this bot no token for it, so a later push
      came from somewhere else: an old copy may still be running, and two copies must never push to one repository.

    Anything else waits for a person's claim (`claim`). [(bot, owner/name)] it claimed."""
    owners = own_repositories(c, org)
    homes = Homes(c)
    candidates = [
        (name, rows[0])
        for name, rows in owners.items()
        if len(rows) == 1
        and rows[0]['state'] == 'active'
        and '/' in str(rows[0]['repo'])
        and name in listed
        and name.split('/')[0] == org.lower()
        and homes.why(rows[0]['id'], name) == NOT_OURS
    ]
    if not candidates:
        return []
    names = _names_of(c, [row for _, row in candidates])
    out = []
    for name, row in candidates:
        if name.split('/', 1)[1] not in names[row['id']]:
            continue
        born, pushed = H.parse_ts(row['created_at']), H.parse_ts(listed[name].get('pushed_at'))
        if not born or not pushed or (pushed - born).total_seconds() > MADE_BEFORE_SLACK:
            continue
        _claimed(c, H.TICO_ACTOR, row['id'], name, 'moved')
        out.append((row['id'], name))
    return out


def claim(c, org, actor, bots=None):
    """A person says the repositories Homes leaves out as another company's are this company's (Health's Agent history
    line, `tico repo claim`): each becomes chosen, as pointing the bot at it in Settings > Agents would. `bots` (ids)
    limits it to those. A repository two bots here have as their own is left alone (both would push to it): point one
    elsewhere first. {"claimed": [{bot, repository}], "left": [{bot, repository, why}]}."""
    homes = Homes(c)
    claimed, left = [], []
    for name, rows in sorted(own_repositories(c, org).items()):
        for row in rows:
            if bots is not None and row['id'] not in bots:
                continue
            why = homes.why(row['id'], name)
            if why == NOT_OURS and len(rows) > 1:
                why = 'shared'
            if why == NOT_OURS:
                _claimed(c, actor, row['id'], name, 'person')
                claimed.append({'bot': row['slug'] or row['id'], 'repository': name})
            elif why == 'shared' or (why and bots is not None):
                left.append({'bot': row['slug'] or row['id'], 'repository': name, 'why': why})
    return {'claimed': claimed, 'left': left}


def _agent_ops():
    from .github_app import AGENT_OPS

    return AGENT_OPS


REPO_CREATION_GRANTS = 'repository-creation-grants'
# Kept as an alias so callers referencing PRODUCT_GRANTS read the single unified map.
PRODUCT_GRANTS = REPO_CREATION_GRANTS


def _bot_creation(grants, bot):
    entry = grants.get(bot)
    return entry is True or (isinstance(entry, dict) and entry.get('bot') is True)


def can_create_repositories(c, bot):
    # Keep this grant outside editable bot definitions; bots cannot grant it to themselves.
    return bot == _agent_ops() or _bot_creation(metadata(c, REPO_CREATION_GRANTS), bot)


def can_create_product_repositories(c, bot):
    """Create product repositories: every bot has it unless the Owner or an admin switched it off for that bot (Chris,
    Oct 17). The unified map keeps only explicit choices: `product: False` is a switch-off, kept until the Owner
    switches it back on, and a bot with no entry, including one made later, has the default. Nothing writes the
    default in, so no migration or template can overwrite an off."""
    return product_creation(metadata(c, REPO_CREATION_GRANTS), bot)


def product_creation(grants, bot):
    entry = grants.get(bot)
    if isinstance(entry, dict):
        return entry.get('product') is not False
    return entry is not False


_NOCASE = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


def nocase(name):
    """A repository name as the `COLLATE NOCASE` columns compare it: ASCII letters folded only."""
    return str(name).translate(_NOCASE)


class Reads:
    """What `access` reads for `bots`, read once for all of them: one query per kind, so a computer
    hosting many bots costs about what one bot does. Rows the answer may not need are read when asked."""

    def __init__(self, c, bots):
        from .shared_bots import _json, source_of

        self.c = c
        bots = list(dict.fromkeys(bots))
        all_configs = {row['bot']: row for row in read_cache.configs(c)}
        self.configs = {bot: all_configs[bot] for bot in bots if bot in all_configs}
        sources = {source_of(_json(row['config'])) for row in self.configs.values()} - {''} - set(self.configs)
        for src in sorted(sources):
            if src in all_configs:
                self.configs[src] = all_configs[src]
        self.chosen = {bot: [] for bot in bots}
        for part in H.chunks(bots):
            for r in c.execute(
                'SELECT bot,full_name,access FROM bot_repo_access WHERE bot IN (%s) ORDER BY bot,full_name'
                % ','.join('?' * len(part)),
                part,
            ):
                self.chosen[r['bot']].append({'full_name': r['full_name'], 'access': r['access']})
        read_cache.prime_metadata(
            c,
            [
                'repositories-confirmed-missing',
                REPO_CREATION_GRANTS,
                *(key for _, key, *_ in FLAGS),
                *ALL_STORED.values(),
            ],
        )
        self.missing = unreachable(c)
        self.creation = metadata(c, REPO_CREATION_GRANTS)
        self.flags = {flag: metadata(c, key) for flag, key, *_ in FLAGS}
        self.all_flags = {flag: metadata(c, key) for flag, key in ALL_STORED.items()}
        self._all_configs = all_configs
        self._enabled = self._bot_repos = self._all = None
        self._ticked = {}

    def _rows(self, sql, keys):
        """`sql` ends where the key list goes: the marks for `keys` are added after it (no str.format, since the
        declaration's SQL has braces of its own)."""
        out = {}
        for part in H.chunks(keys):
            out.update((r[0], r) for r in self.c.execute(sql + ','.join('?' * len(part)) + ')', part))
        return out

    def enabled(self, name):
        """The enabled repository row (full_name, default_branch, setup_command) by this name, or None."""
        if self._enabled is None:
            self._enabled = {
                nocase(r['full_name']): r
                for r in self.c.execute(
                    'SELECT full_name,default_branch,setup_command FROM repositories WHERE enabled=1'
                )
            }
        return self._enabled.get(nocase(name))

    def all_mode(self):
        """Every bot's own repository, and the enabled shared ones, for a bot granted all of them."""
        if self._all is None:
            self._all = (
                [row['repo'] for row in self._all_configs.values()],
                [r[0] for r in self.c.execute('SELECT full_name FROM repositories WHERE enabled=1 AND bot_repo=0')],
            )
        return self._all

    def all_ticked(self, org):
        """{lowercase name: owner/name} of the shared repositories All ticked repos reaches: the enabled ones, less
        bot repositories. The same for every bot, so it is worked out once and shared: a caller must not change it."""
        from .github_app import repo_of

        if org not in self._ticked:
            repos, shared = self.all_mode()
            bot_repos = {str(repo_of(repo, org) or '').lower() for repo in repos}
            self._ticked[org] = {
                name.lower(): name
                for name in shared
                if name.lower() not in bot_repos and not name.split('/')[1].lower().startswith('bot-')
            }
        return self._ticked[org]


def access(c, bot, org, reads=None):
    """`reads` (a `Reads` covering `bot`) when the caller answers for many bots."""
    from .github_app import repo_of
    from .shared_bots import _json, source_of

    reads = reads or Reads(c, [bot])
    row = reads.configs.get(bot)
    if not row:
        raise Problem('not_found', 'No such bot', 404)
    config = json.loads(row['config'] or '{}')
    mode, all_access = config.get('repo_access_mode', 'own'), config.get('repo_all_access', 'write')
    source = source_of(_json(row['config'])) or bot
    own_row = reads.configs.get(source)
    own = repo_of(own_row['repo'] if own_row else '', org)
    chosen = [dict(r) for r in reads.chosen[bot]]
    for flag, stored in reads.flags.items():
        flagged = {str(name).lower() for name in stored.get(bot) or ()}
        for r in chosen:
            if r['access'] == 'write' and r['full_name'].lower() in flagged:
                r[flag] = True
    # All ticked repos' own per-repository opt-ins, whatever the mode: the editor shows them there, and they apply
    # while that mode is on with Write.
    ticked = {}
    for flag, stored in reads.all_flags.items():
        for name in stored.get(bot) or ():
            ticked.setdefault(str(name).lower(), {'full_name': str(name)})[flag] = True
    grants = {}
    if mode == 'all':
        grants = {key: {'full_name': name, 'access': all_access} for key, name in reads.all_ticked(org).items()}
        for key, grant in grants.items():
            if all_access == 'write':
                grant.update({flag: True for flag in STORED if ticked.get(key, {}).get(flag)})
    elif mode == 'chosen':
        grants = {r['full_name'].lower(): r for r in chosen if reads.enabled(r['full_name'])}
    if own:
        grants[own.lower()] = {'full_name': own, 'access': 'write'}
    missing = reads.missing
    effective = [
        r
        for _, r in sorted(grants.items())
        if (r['full_name'].lower() not in missing or r['full_name'].lower() == str(own).lower())
        and org
        and r['full_name'].split('/')[0].lower() == org.lower()
    ]
    # What All ticked repos covers by configuration, whether GitHub reaches it this minute or not: `effective` is
    # what the bot reaches now.
    covered = [n for _, n in sorted(reads.all_ticked(org).items()) if org and n.split('/')[0].lower() == org.lower()]
    return {
        'mode': mode,
        'all_access': all_access,
        'chosen': chosen,
        'all_repos': [ticked[k] for k in sorted(ticked)],
        'all_ticked': covered,
        'effective': effective,
        'create_repositories': bot == _agent_ops() or _bot_creation(reads.creation, bot),
        'create_product_repositories': product_creation(reads.creation, bot),
    }


def set_access(
    c, bot, body, org, actor, legacy=False, team_list=False, own_click=True, owner=False, default=False, managed=()
):
    """`team_list`: an Owner's or admin's terms, any repository on the team list. Without it, only a repository in use,
    and a bot's own only when it is in `managed` (lowercased names). `own_click` is False when a bot's turn makes the
    change for a person: it may grant with their rights, but not let a bot run workflows or edit workflow files.
    `owner`: the Owner is making the change. `default`: Tico gives a seat's bot its template's access
    (`seat_default`); the event says so, and it is not a choice (`untouched`)."""
    from .github_app import repo_of, save_extra_repos

    before = access(c, bot, org)
    if body.create_repositories is not None:
        from .github_app import AGENT_OPS

        if not team_list or not H.is_human(actor):
            raise Problem('forbidden', 'Only an Owner or admin grants repository creation', 403)
        if bot == AGENT_OPS and not body.create_repositories:
            raise Problem('forbidden', 'Agent Ops retains its built-in repository creation access', 403)
    product = body.create_product_repositories
    if product is not None and product != before['create_product_repositories']:
        # On by default. Switching it back on after an off widens a bot, so it is the Owner's own click, as the Owner
        # creates product repositories themselves. Switching it off is a narrowing: an admin may too.
        if product and not (owner and own_click and H.is_human(actor)):
            raise Problem(
                'forbidden', 'Only the Owner turns on Create product repositories, in the bot\'s settings', 403
            )
        if not product and (not team_list or not H.is_human(actor)):
            raise Problem('forbidden', 'Only the Owner or an admin turns off Create product repositories', 403)
    wanted = {}
    was = {flag: {r['full_name'].lower() for r in before['chosen'] if r.get(flag)} for flag in STORED}
    flagged = {flag: set(names) for flag, names in was.items()}
    stored = {r['full_name'].lower(): r['access'] for r in before['chosen']}
    chosen = body.chosen
    if chosen is None and not team_list and body.mode == 'chosen' and before['mode'] != 'chosen':
        chosen = [Grant(**r) for r in before['chosen']]  # kept choices apply again: on the same terms as new ones
    for grant in chosen or []:
        name = repo_of(grant.full_name, org)
        if not name or name.split('/')[0].lower() != org.lower():
            raise Problem('github_repo', 'Choose a repository in the connected account or organization', 422)
        existing = c.execute('SELECT enabled FROM repositories WHERE full_name=?', (name,)).fetchone()
        had = stored.get(name.lower())
        widens = had != 'write' and had != grant.access
        if not team_list and (legacy or widens) and (not existing or not existing['enabled']):
            raise Problem('github_repo', 'Ask an Owner or admin to tick it in Settings > General > Repositories', 422)
        if (
            not team_list
            and (widens or before['mode'] != 'chosen')
            and name.lower() not in managed
            and is_bot_repository(c, name, org)
        ):
            raise Problem('forbidden', 'An Owner or admin chooses bot repositories', 403)
        if legacy and team_list:
            c.execute(
                'INSERT INTO repositories(id,full_name,enabled,updated_at) VALUES(?,?,1,?) '
                'ON CONFLICT(full_name) DO UPDATE SET enabled=1',
                (uuid.uuid4().hex, name, H.now()),
            )
        elif not c.execute('SELECT 1 FROM repositories WHERE full_name=?', (name,)).fetchone():
            raise Problem('github_repo', 'Choose a repository from the team list', 422)
        wanted[name.lower()] = (name, grant.access)
        for flag, _, label, verb, _ in FLAGS:
            value = getattr(grant, flag)
            if value and grant.access != 'write':
                raise Problem('github_repo', label + ' needs write access to ' + name, 422)
            if (
                value is not None
                and value != (name.lower() in was[flag])
                and (not team_list or not H.is_human(actor) or not own_click)
            ):
                raise Problem(
                    'forbidden',
                    'Only an Owner or admin lets a bot ' + verb + ', themselves in Settings > General > Repositories',
                    403,
                )
            # Left out, a grant keeps its setting while it stays write.
            if value or value is None and name.lower() in was[flag] and grant.access == 'write':
                flagged[flag].add(name.lower())
            else:
                flagged[flag].discard(name.lower())
    # All ticked repos' opt-ins, per repository, on the same terms as a chosen grant's: write access (All ticked repos
    # set to Write), an Owner's or admin's own click. Left out, a repository keeps its tick while access stays Write.
    all_access = body.all_access or before['all_access']
    reach = Reads(c, [bot]).all_ticked(org)
    named = {r['full_name'].lower(): r['full_name'] for r in before['all_repos']}
    all_was = {flag: {r['full_name'].lower() for r in before['all_repos'] if r.get(flag)} for flag in STORED}
    all_flagged = {flag: set(names) for flag, names in all_was.items()}
    for grant in body.all_repos or []:
        name = repo_of(grant.full_name, org)
        if not name or name.split('/')[0].lower() != org.lower():
            raise Problem('github_repo', 'Choose a repository in the connected account or organization', 422)
        named.setdefault(name.lower(), reach.get(name.lower()))
        for flag, _, label, verb, _ in FLAGS:
            value = getattr(grant, flag)
            if value and all_access != 'write':
                raise Problem('github_repo', label + ' needs All ticked repos set to Write', 422)
            if (
                value is not None
                and value != (name.lower() in all_was[flag])
                and (not team_list or not H.is_human(actor) or not own_click)
            ):
                raise Problem(
                    'forbidden',
                    'Only an Owner or admin lets a bot ' + verb + ', themselves in Settings > General > Repositories',
                    403,
                )
            # One since unticked in Settings > General > Repositories may keep its tick or lose it, never gain one.
            if value and name.lower() not in reach and name.lower() not in all_was[flag]:
                raise Problem(
                    'github_repo', name + ' is not one of the ticked repositories All ticked repos reaches', 422
                )
            if value:
                all_flagged[flag].add(name.lower())
            elif value is False:
                all_flagged[flag].discard(name.lower())
    if all_access != 'write':
        all_flagged = {flag: set() for flag in STORED}  # Read for every ticked repository: the ticks go
    for flag, stored in ALL_STORED.items():
        if all_flagged[flag] != all_was[flag]:
            flags = metadata(c, stored)
            flags[bot] = sorted(named[key] for key in all_flagged[flag])
            if not flags[bot]:
                flags.pop(bot)
            save_metadata(c, stored, flags)
    config = json.loads(BS.one(c, bot)[0] or '{}')
    config.update(repo_access_mode=body.mode, repo_all_access=all_access)
    BS.write(c, bot, config)
    if body.chosen is not None:
        c.execute('DELETE FROM bot_repo_access WHERE bot=?', (bot,))
        c.executemany(
            'INSERT INTO bot_repo_access VALUES(?,?,?)', [(bot, name, level) for name, level in wanted.values()]
        )
        for flag, stored in STORED.items():
            flags = metadata(c, stored)
            names = sorted(wanted[key][0] for key in flagged[flag] if key in wanted)
            if names:
                flags[bot] = names
            else:
                flags.pop(bot, None)
            if flags != metadata(c, stored):
                save_metadata(c, stored, flags)
    if body.create_repositories is not None or (
        product is not None and product != before['create_product_repositories']
    ):
        grants = metadata(c, REPO_CREATION_GRANTS)
        raw = grants.get(bot)
        entry = dict(raw) if isinstance(raw, dict) else ({'bot': True} if raw is True else {})
        if body.create_repositories is not None:
            if body.create_repositories:
                entry['bot'] = True
            else:
                entry.pop('bot', None)
        if product is not None and product != before['create_product_repositories']:
            entry['product'] = bool(product)  # an explicit choice either way; an off must stick
        if entry:
            grants[bot] = entry
        else:
            grants.pop(bot, None)
        save_metadata(c, REPO_CREATION_GRANTS, grants)
    after = access(c, bot, org)
    # Kept flags apply again when a grant returns to effect (Own or All back to Chosen, Own or Chosen back to All): that is
    # a gain too.
    for flag, _, _, verb, _ in FLAGS:
        had = {r['full_name'].lower() for r in before['effective'] if r.get(flag)}
        if any(r.get(flag) and r['full_name'].lower() not in had for r in after['effective']) and (
            not team_list or not H.is_human(actor) or not own_click
        ):
            raise Problem(
                'forbidden',
                'Only an Owner or admin lets a bot ' + verb + ', themselves in Settings > General > Repositories',
                403,
            )
    save_extra_repos(
        c, bot, [r['full_name'] for r in after['chosen'] if r['access'] == 'write'] if body.mode == 'chosen' else []
    )
    lost = stopped(before, after)
    detail = {'before': before, 'after': after, **lost, **({'default': True} if default else {})}
    H.event(c, actor, 'bot.repos_changed', bot, detail)
    # An access request for a repository this bot reaches now closes itself (backend/access_requests.py).
    from . import access_requests

    access_requests.settled(c, subject='bot:' + bot, resource_type='repository', actor=actor)
    return {**after, **lost}


def new_bot_default(c, fallback='read'):
    """The team's New agents get (a key of NEW_BOT_ACCESS), or `fallback` while nobody has chosen: a bot made in
    Settings, by hiring, from a template or as a shared bot's branch reads every repository in use."""
    chosen = metadata(c, SETTINGS).get('new_bot_default')
    return chosen if chosen in NEW_BOT_ACCESS else fallback


def chosen_keeping(c, before, repository, org):
    """The Chosen repos grants a bot keeps when `repository` is added at its own level, and how many it moved from All
    ticked repos (None when it was not there). All ticked repos has one level for every repository, so a bot on it
    moves to Chosen repos with each ticked repository it reaches now at the level it has, Run workflows and Edit
    workflow files as they are: nothing gets wider or narrower. Each ticked one All ticked repos covers is kept, one
    GitHub cannot reach this minute too. Its own repository is not a grant; it stays write whatever the mode."""
    moved = None
    if before['mode'] == 'chosen':
        keep = [Grant(**r) for r in before['chosen']]
    elif before['mode'] == 'all':
        access = before['all_access']
        opted = {r['full_name'].lower(): r for r in before['all_repos']} if access == 'write' else {}
        keep = [
            Grant(
                full_name=name,
                access=access,
                **{flag: True for flag in STORED if opted.get(name.lower(), {}).get(flag)},
            )
            for name in before['all_ticked']
        ]
        moved = len([g for g in keep if g.full_name.lower() != repository.lower()])
    else:
        keep = []
    return [g for g in keep if g.full_name.lower() != repository.lower()], moved


def card_access(catalog_dir, template):
    """The repository access a template's card declares for a bot made from it (templates/catalog/<template>/card.yaml
    `repo_access_mode`, own or all, and `repo_all_access`, read or write, read when left out), or {} when it declares
    none. No shipped card declares any; a card added to the catalog may."""
    from pathlib import Path

    import yaml

    if not template:
        return {}
    try:
        card = yaml.safe_load((Path(catalog_dir) / template / 'card.yaml').read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(card, dict):
        return {}
    mode, level = card.get('repo_access_mode'), card.get('repo_all_access', 'read')
    if mode not in ('own', 'all') or level not in ('read', 'write'):
        return {}
    return {'repo_access_mode': mode, 'repo_all_access': level}


def untouched(c, bot):
    """Whether nobody has chosen the bot's repository access: it has no chosen grant, and every change to it (each is a
    `bot.repos_changed` event) was a default Tico gave (`default`), never a person's, Agent Ops' or a bot's for one. A
    choice stands, an off included, as a routine's does (routines.untouched)."""
    if c.execute('SELECT 1 FROM bot_repo_access WHERE bot=? LIMIT 1', (bot,)).fetchone():
        return False
    for (detail,) in c.execute("SELECT detail FROM events WHERE action='bot.repos_changed' AND target=?", (bot,)):
        try:
            said = json.loads(detail or '{}')
        except ValueError:
            return False
        if not (isinstance(said, dict) and said.get('default')):
            return False
    return True


def _org(c):
    try:
        row = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    except sqlite3.OperationalError:
        return ''  # GitHub was never set up here
    return str(row[0] or '') if row else ''


def seat_default(c, catalog_dir, bot, actor, new=False):
    """A seat's bot gets the access its template's card declares (`card_access`) on All repos in use, so every
    repository In use now and later reaches it at that level, with Run workflows and Edit workflow files off: a bot
    that writes pushes to the team's repository, never a fork. Only while nobody has chosen for it (`untouched`) and
    it is still on Their own repo, or, for a bot just made to fill the seat (`new`), still reading All repos in use
    where it started: a startup never turns an existing bot's read into write. Audited as `bot.repos_changed` with `default`.
    Returns whether it changed the bot."""
    declared = BS.read(c, bot)
    want = card_access(catalog_dir, declared.get('template'))
    mode = declared.get('repo_access_mode') or 'own'
    level = 'write' if want.get('repo_all_access') == 'write' else 'read'
    started = mode == 'own' or (
        new and mode == 'all' and declared.get('repo_all_access') == 'read' and level == 'write'
    )
    if want.get('repo_access_mode') != 'all' or not started:
        return False
    if not untouched(c, bot):
        return False
    body = RepoAccessUpdate(mode='all', all_access=level)
    set_access(c, bot, body, _org(c), actor, default=True)
    return True


def stopped(before, after):
    """What a change takes away, said on its reply and in its audit event: `stopped`, the grants that applied before
    and no longer do (a repository gone, or write turned to read), `workflows_stopped` for repositories it may no
    longer run workflows in, `workflow_edits_stopped` for those it may no longer edit workflow files in, and
    `creation_stopped` when repository creation was taken away. A switch to own keeps the chosen rows, but they stop
    applying."""
    kept = {(r['full_name'].lower(), r['access']) for r in after['effective']}
    out = {
        'stopped': [
            {'full_name': r['full_name'], 'access': r['access']}
            for r in before['effective']
            if (r['full_name'].lower(), r['access']) not in kept
        ]
    }
    for flag, _, _, _, key in FLAGS:
        still = {r['full_name'].lower() for r in after['effective'] if r.get(flag)}
        lost = [r['full_name'] for r in before['effective'] if r.get(flag) and r['full_name'].lower() not in still]
        if lost:
            out[key] = lost
    if before['create_repositories'] and not after['create_repositories']:
        out['creation_stopped'] = True
    if before.get('create_product_repositories') and not after.get('create_product_repositories'):
        out['product_creation_stopped'] = True
    return out


def started(before, after):
    """What a change gives that only a person's own click may: `workflows_started`, the repositories the bot may now run
    workflows in (a tick, or a kept tick coming back into effect) or may once its grant applies (a tick kept on a grant
    not in effect yet), `workflow_edits_started` the same for editing workflow files, and `product_creation_started`
    when Create product repositories turns back on. Agent Ops acting for a person puts these on a Confirm card
    (`bot_set`)."""
    out = {}
    for flag, *_ in FLAGS:
        names = []
        for kind in ('effective', 'chosen', 'all_repos'):
            had = {r['full_name'].lower() for r in before[kind] if r.get(flag)}
            names += [
                r['full_name']
                for r in after[kind]
                if r.get(flag) and r['full_name'].lower() not in had and r['full_name'] not in names
            ]
        if names:
            out[STARTED[flag]] = names
    if not before.get('create_product_repositories') and after.get('create_product_repositories'):
        out['product_creation_started'] = True
    return out


def describe_stopped(result):
    """`Acme/product (write), repository creation` for a reply or a card."""
    parts = [r['full_name'] + ' (' + r['access'] + ')' for r in result.get('stopped') or []]
    parts += [name + ' (run workflows)' for name in result.get('workflows_stopped') or []]
    parts += [name + ' (edit workflow files)' for name in result.get('workflow_edits_stopped') or []]
    parts += ['repository creation'] if result.get('creation_stopped') else []
    return ', '.join(parts + (['product repository creation'] if result.get('product_creation_stopped') else []))


LEVEL = {'read': 'read-only', 'write': 'write'}


def _short(full_name):
    return str(full_name).split('/')[-1]


def _and(names):
    names = list(names)
    return names[0] if len(names) == 1 else ', '.join(names[:-1]) + ' and ' + names[-1]


def preview_change(c, settings, actor, bot, body):
    """`plain_change` for a card made outside `bot_set` (a carried hand-off): the change tried as the person who would
    confirm it, then rolled back. None when the try is refused; the card then reads the request (`plain_request`)."""
    try:
        update = RepoAccessUpdate(**(body if isinstance(body, dict) else {}))
    except ValueError:
        return None
    row = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    org = row['org'] if row else getattr(settings, 'github_owner', '')
    found = H.bot(c, bot) or {}
    name = found.get('display_name') or found.get('slug') or bot
    try:
        return tried(c, bot, update, org, actor, name)
    except Problem:
        return None


def needs_card(result):
    """Whether a change Agent Ops makes for a person goes on their Confirm card (`bot_set`, and the settings catalogue's
    class for it): it gives what only their own click may (`started_at`), or takes something away."""
    return bool(
        result.get('workflows_started')
        or result.get('workflow_edits_started')
        or result.get('product_creation_started')
        or result.get('stopped')
        or result.get('creation_stopped')
        or result.get('workflows_stopped')
        or result.get('workflow_edits_stopped')
        or result.get('product_creation_stopped')
    )


def trial(c, bot, update, org, actor, **terms):
    """The change made as the person's own click on its card would make it (`terms`: `_terms`), then rolled back:
    `access()` before it and what it did (`set_access` and `started_at`), or the refusal that click would get."""
    c.execute('SAVEPOINT repo_preview')
    try:
        before = access(c, bot, org)
        result = set_access(c, bot, update, org, actor, **(terms or {'team_list': True}))
        return before, {**result, **started(before, access(c, bot, org))}
    finally:
        c.execute('ROLLBACK TO repo_preview')
        c.execute('RELEASE repo_preview')


def tried(c, bot, update, org, actor, name):
    """`trial` in plain words (`plain_change`)."""
    return plain_change(name, *trial(c, bot, update, org, actor))


def card_words(c, settings, auth, who, bot, body):
    """For the settings catalogue (settings_catalog.plan), the change Agent Ops would make for a person tried as that
    person's own click: (whether it needs their Confirm card, the card's plain words). It needs one exactly when
    `bot_set` would make one, a kept Run workflows or Edit workflow files tick coming back included. A change that
    click could not make (no write access for either tick, an admin turning Create product repositories on) is refused
    now, so no card is made for it."""
    if auth.system_bot(bot) and who.role != 'owner':
        raise Problem('forbidden', 'Only the Owner changes Built-in bots', 403)
    try:
        update = RepoAccessUpdate(**(body if isinstance(body, dict) else {}))
    except ValueError as exc:
        raise Problem(
            'validation', 'Bot repositories takes {"mode": "own|all|chosen", ...}: ' + str(exc)[:200], 422
        ) from exc
    row = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    org = row['org'] if row else getattr(settings, 'github_owner', '')
    found = H.bot(c, bot) or {}
    name = found.get('display_name') or found.get('slug') or bot
    before, result = trial(c, bot, update, org, who.actor, **_terms(c, auth, who, org))
    return needs_card(result), plain_change(name, before, result)


def plain_change(name, before, result):
    """What a repository access change does, in one or two plain sentences for a person's Confirm card: `Security
    Engineer: read-only on tico (was write). Loses access to tico-pages and tico-docs.` `before` is
    `access()` before the change, `result` what `set_access` returned."""
    was = {r['full_name'].lower(): r for r in before['effective']}
    now = {r['full_name'].lower(): r for r in result['effective']}
    changed = [
        f"{LEVEL[now[k]['access']]} on {_short(now[k]['full_name'])} (was {LEVEL[was[k]['access']]})"
        for k in sorted(now)
        if k in was and now[k]['access'] != was[k]['access']
    ]
    gained = [f"{LEVEL[now[k]['access']]} on {_short(now[k]['full_name'])}" for k in sorted(now) if k not in was]
    lost = [_short(was[k]['full_name']) for k in sorted(was) if k not in now]
    lines = ['; '.join(changed)] if changed else []
    if gained:
        lines.append('gets ' + _and(gained))
    # A tick kept for a grant not in effect yet (another mode, or All ticked repos on Read) says when it starts.
    for flag, verb, risk in (
        ('run_workflows', 'run workflows', "it can start CI there, and CI uses that repository's secrets"),
        (
            'edit_workflows',
            'edit workflow files',
            "a workflow it pushes on a branch runs with that repository's secrets before review",
        ),
    ):
        names = result.get(STARTED[flag]) or []
        ticked = {r['full_name'].lower() for r in result.get('all_repos') or () if r.get(flag)}
        groups = {
            '': [],
            ' once All ticked repos is on with Write': [],
            ' once Chosen repos is on with Write there': [],
        }
        for n in names:
            groups[
                ''
                if now.get(n.lower(), {}).get(flag)
                else ' once All ticked repos is on with Write'
                if n.lower() in ticked
                else ' once Chosen repos is on with Write there'
            ].append(n)
        for when, group in groups.items():
            if group:
                lines.append('may ' + verb + ' in ' + _and(_short(n) for n in group) + when + ': ' + risk)
    if result.get('product_creation_started'):
        lines.append('may create product repositories again')
    if lost:
        lines.append('loses access to ' + _and(lost))
    if result.get('workflows_stopped'):
        lines.append('can no longer run workflows in ' + _and(_short(n) for n in result['workflows_stopped']))
    if result.get('workflow_edits_stopped'):
        lines.append(
            'can no longer edit workflow files in ' + _and(_short(n) for n in result['workflow_edits_stopped'])
        )
    if result.get('creation_stopped'):
        lines.append('can no longer create repositories')
    if result.get('product_creation_stopped'):
        lines.append('can no longer create product repositories')
    if not lines:
        return name + ': no change to the repositories it can reach.'
    return name + ': ' + '. '.join(line[0].upper() + line[1:] if i else line for i, line in enumerate(lines)) + '.'


def plain_request(name, body):
    """The same card read from the request alone, when trying it first was refused (`preview_change`): what it is set
    to. A field the request leaves out keeps what is stored (`set_access`), so the line says so instead of guessing."""
    body = body if isinstance(body, dict) else {}
    mode = body.get('mode')
    if mode == 'own':
        what = 'only its own repository'
    elif mode == 'all':
        what = (
            LEVEL.get(body['all_access'], 'write') if body.get('all_access') else 'the access level set before'
        ) + ' on every repository the team uses'
    elif mode == 'chosen':
        if body.get('chosen') is None:
            what = 'the repositories picked for it before, again'
        else:
            chosen = [g for g in body['chosen'] if isinstance(g, dict)]
            what = (
                (
                    '; '.join(
                        f"{LEVEL.get(g.get('access') or 'write', 'write')} on {_short(g.get('full_name'))}"
                        for g in chosen
                    )
                    + ', besides its own repository'
                )
                if chosen
                else 'only its own repository'
            )
    else:
        what = 'its repository access changes'
    if body.get('create_repositories') is True:
        what += '; may create repositories'
    elif body.get('create_repositories') is False:
        what += '; may no longer create repositories'
    if body.get('create_product_repositories') is True:
        what += '; may create product repositories'
    elif body.get('create_product_repositories') is False:
        what += '; may no longer create product repositories'
    return name + ': ' + what + '.'


def sync(service):
    with service.repository_sync_lock:
        return _sync(service)


def _sync(service):
    if service.repository_stop.is_set():
        return 'stopped'
    row = service.row()
    installation = service.installation() if row else None
    if not installation:
        return 'not_installed'
    if service.repository_stop.is_set():
        return 'stopped'
    token, _ = service.mint(None, {'contents': 'read', 'metadata': 'read'})
    headers = {'Authorization': 'Bearer ' + token}
    repos, page, chosen = [], 1, ''
    while True:
        if service.repository_stop.is_set():
            return 'stopped'
        response = service._call(
            'GET', '/installation/repositories', params={'per_page': 100, 'page': page}, headers=headers
        )
        if response.status_code >= 300:
            raise Problem('github_repositories', 'GitHub could not list repositories; retry Refresh', 502)
        listing = response.json()
        batch = listing['repositories']
        chosen = chosen or str(listing.get('repository_selection') or '')
        repos.extend(r for r in batch if r['full_name'].split('/')[0].lower() == row['org'].lower())
        if len(batch) < 100:
            break
        page += 1
    if service.repository_stop.is_set():
        return 'stopped'
    with service.store.read() as c:
        from .github_app import repo_of

        own = {str(repo_of(r[0], row['org']) or '').lower() for r in c.execute('SELECT repo FROM bot_config')}
        previous = {r['full_name'].lower(): dict(r) for r in c.execute('SELECT * FROM repositories')}
        seen = metadata(c, SEEN_IDS)
    # A first guess from this snapshot, so setup files are read only for the ones to tick; settled in the write below.
    soon = to_tick(repos, previous, own, chosen, row['created_at'], seen)
    for repo in repos:
        if service.repository_stop.is_set():
            return 'stopped'
        old = previous.get(repo['full_name'].lower(), {})
        repo['setup_command'], repo['setup_source'] = old.get('setup_command'), old.get('setup_source')
        if not (old.get('enabled') or repo['full_name'].lower() in soon) or old.get('setup_source') == 'settings':
            continue
        absent_files = 0
        for filename in ('tico.json', 'conductor.json'):
            if service.repository_stop.is_set():
                return 'stopped'
            try:
                response = service._call(
                    'GET',
                    f"/repos/{repo['full_name']}/contents/{filename}",
                    headers=headers,
                    params={'ref': repo['default_branch']} if repo.get('default_branch') else {},
                )
            except Problem:
                break
            if response.status_code == 404:
                absent_files += 1
                continue
            if response.status_code >= 300:
                break
            try:
                data = response.json()
                if data.get('size', 0) > 1024 * 1024:
                    continue
                config = json.loads(base64.b64decode(data['content']))
                command = config.get('setup') if filename == 'tico.json' else (config.get('scripts') or {}).get('setup')
                if isinstance(command, str) and len(command.encode('utf-8')) <= 4096:
                    repo['setup_command'], repo['setup_source'] = command, filename
                    break
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        if absent_files == 2:
            repo['setup_command'], repo['setup_source'] = None, None
    if service.repository_stop.is_set():
        return 'stopped'
    with service.store.transaction() as c:
        from .github_app import repo_of

        # The App and its installation as stored now: a reconnect while GitHub answered makes this listing another's.
        now = c.execute("SELECT app_id,org,installation_id,created_at FROM github_app WHERE id='app'").fetchone()
        if not now or (now['app_id'], now['org'].lower(), now['installation_id'], now['created_at']) != (
            row['app_id'],
            row['org'].lower(),
            installation,
            row['created_at'],
        ):
            return 'replaced'
        # Settled now, not from the snapshot: a row written meanwhile (a product repository's receipt, a person's
        # untick) is not new, and who owns each repository is as it stands now, for the ticks and the cap alike. Only
        # the first plan's are ticked (their setup files were read), first in line for the cap; one that became
        # eligible only now is left for the next sync, unwritten, so it is still first sight then.
        own = {str(repo_of(r[0], row['org']) or '').lower() for r in c.execute('SELECT repo FROM bot_config')}
        ticks = to_tick(
            sorted(repos, key=lambda r: r['full_name'].lower() not in soon),
            {r['full_name'].lower(): dict(r) for r in c.execute('SELECT * FROM repositories')},
            own,
            chosen,
            row['created_at'],
            metadata(c, SEEN_IDS),
        )
        later = {name for name in ticks if name not in soon}
        seen = metadata(c, SEEN_IDS)
        c.execute('UPDATE repositories SET reachable=0')
        for repo in repos:
            name = repo['full_name']
            if name.lower() in later:
                continue
            bot_repo = _bot_repo(name.lower(), own)
            reason = ticks.pop(name.lower(), None)  # once, should GitHub list it twice
            _replaced(c, name, repo.get('id'), seen)
            c.execute(
                'INSERT INTO repositories(id,full_name,github_id,bot_repo,enabled,default_branch,setup_command,'
                'setup_source,reachable,last_seen_at,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,1,?,?) ON CONFLICT(full_name) DO UPDATE SET bot_repo=excluded.bot_repo,'
                'github_id=COALESCE(excluded.github_id,repositories.github_id),'
                'default_branch=excluded.default_branch,reachable=1,last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at,'
                "setup_command=CASE WHEN repositories.setup_source='settings' THEN repositories.setup_command ELSE excluded.setup_command END,"
                "setup_source=CASE WHEN repositories.setup_source='settings' THEN 'settings' ELSE excluded.setup_source END",
                (
                    uuid.uuid4().hex,
                    name,
                    repo.get('id'),
                    bot_repo,
                    int(bool(reason)),
                    repo.get('default_branch'),
                    repo['setup_command'],
                    repo['setup_source'],
                    H.now(),
                    H.now(),
                ),
            )
            if reason:
                after = dict(c.execute('SELECT * FROM repositories WHERE full_name=?', (name,)).fetchone())
                H.event(
                    c, 'system', 'repositories.changed', name, {'before': {'enabled': 0}, 'after': after, reason: True}
                )
        save_metadata(c, SEEN_IDS, seen)
        save_metadata(c, 'repositories-reachability-verified', {'done': True})
        save_metadata(
            c,
            'repositories-confirmed-missing',
            {
                r['full_name'].lower(): time.time()
                for r in c.execute('SELECT full_name FROM repositories WHERE reachable=0')
            },
        )
        save_metadata(c, 'repositories-archived', {r['full_name'].lower(): bool(r.get('archived')) for r in repos})
        save_metadata(
            c, 'repositories-sizes', {r['full_name'].lower(): r.get('size', 0) for r in repos if r.get('size')}
        )
        save_metadata(
            c, CREATED_ON_GITHUB, {r['full_name'].lower(): r['created_at'] for r in repos if r.get('created_at')}
        )
        save_selection(c, chosen)
        heal(c, row['org'], {r['full_name'].lower(): r for r in repos})
        save_metadata(c, 'repositories-synced', {'day': H.now()[:10]})
    repository_health(service)
    return 'synced'


# GitHub names at most 500 repositories in one token: past this many In use, a new one starts out of use.
AUTO_TICK_CAP = 400


def _instant(text):
    """GitHub's or Tico's ISO time as an aware UTC datetime, or None when there is none to read."""
    try:
        when = datetime.fromisoformat(str(text or '').replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _bot_repo(name, own):
    """Whether lowercase `name` is a bot's repository as the `bot_repo` column keeps it: a `bot-` name or a bot's own."""
    return int(name.split('/')[1].startswith('bot-') or name in own)


def _replaced(c, name, github_id, seen):
    """Another repository now holds `name` on GitHub (the one there before was renamed, moved or deleted): its row's GitHub id
    goes to `seen` (still known, should it come back under another name), and a tick it had is taken off, audited as
    `repositories.changed` by the system. The new one starts out of use, as a renamed one does."""
    stored = c.execute('SELECT * FROM repositories WHERE full_name=?', (name,)).fetchone()
    if not (stored and stored['github_id'] and github_id and stored['github_id'] != github_id):
        return
    seen[str(stored['github_id'])] = H.now()
    if stored['enabled']:
        c.execute('UPDATE repositories SET enabled=0, updated_at=? WHERE full_name=?', (H.now(), name))
        after = dict(c.execute('SELECT * FROM repositories WHERE full_name=?', (name,)).fetchone())
        detail = {'before': dict(stored), 'after': after, 'replaced_on_github': True}
        H.event(c, 'system', 'repositories.changed', after['full_name'], detail)


def to_tick(repos, rows, own, chosen, connected, seen=()):
    """{lowercase name: audit reason} of the product repositories to put In use on first sight, audited as
    `repositories.changed` by the system. First sight: no row under its name or its GitHub id (`rows`, by lowercase
    name), so a repository renamed or moved starts out of use under its new name, as an old one does. With the App installed on selected repositories, each one a
    person picked there (`picked_on_github`); otherwise each one created on GitHub after this company's App was
    connected (`github_app.created_at`, `new_on_github`). Never one created before (an old repository renamed or moved
    in included), one whose listing or App has no time, a bot's (a `bot-` or `emp-` name, or a bot's own) or an
    archived one, and none past AUTO_TICK_CAP In use, counted with `own` as it now stands. One a person later takes out
    of use stays out."""
    since = _instant(connected)
    listed = {repo['full_name'].lower() for repo in repos}
    ids = {r['github_id'] for r in rows.values() if r.get('github_id')} | {int(i) for i in seen}
    ticked = sum(  # shared ones only: a bot's name (`bot-`, `emp-`) takes no place, its tick kept as it is
        1
        for name, r in rows.items()
        if r['enabled']
        and not (_bot_repo(name, own) if name in listed else r['bot_repo'])
        and not name.split('/')[1].startswith(('bot-', 'emp-'))
    )
    out = {}
    for repo in repos:
        name = repo['full_name'].lower()
        if name in rows or name in out or (repo.get('id') and repo['id'] in ids) or ticked >= AUTO_TICK_CAP:
            continue
        if name in own or repo.get('archived') or name.split('/')[1].startswith(('bot-', 'emp-')):
            continue
        created = _instant(repo.get('created_at'))
        if chosen == 'selected' or (since and created and created > since):
            out[name] = 'picked_on_github' if chosen == 'selected' else 'new_on_github'
            ticked += 1
    return out


def repository_health(service):
    from .health import note_github_token
    from .github_app import repo_of

    with service.store.read() as c:
        confirmed = unreachable(c)
        # Only an enabled repository confirmed missing is named, less the bots' own: every bot's is read only for one.
        named = (
            [
                r['full_name']
                for r in c.execute('SELECT full_name,enabled FROM repositories WHERE reachable=0 ORDER BY full_name')
                if r['full_name'].lower() in confirmed and r['enabled']
            ]
            if confirmed
            else []
        )
        missing = []
        if named:
            row = service.row(c)
            org = row['org'] if row else ''
            own = {str(repo_of(r[0], org) or '').lower() for r in c.execute('SELECT repo FROM bot_config')}
            missing = [name + ' is not reachable' for name in named if name.lower() not in own]
    note_github_token(
        service.store,
        '; '.join(missing) or None,
        'Refresh Settings > General > Repositories or check the GitHub App installation.',
    )


def workflow_health(service, accepted, refused=False, flag='run_workflows'):
    """Remember whether the installation lets repositories with `flag` have the permission it raises (run workflows:
    Actions: write; edit workflows: Workflows: write), and whether GitHub refused that token although it does, for
    Health; written only when it changes. `refused=None` keeps what was learned about the refusal while the
    installation still reports the permission."""
    key = STORED[flag] + ':accepted'
    with service.store.read() as c:
        saved = metadata(c, key)
        if refused is None:
            refused = bool(accepted and saved.get('accepted') is True and saved.get('refused'))
        state = {'accepted': accepted, 'refused': refused}
        if {'accepted': saved.get('accepted'), 'refused': bool(saved.get('refused'))} == state:
            return
    with service.store.transaction() as c:
        save_metadata(c, key, {**state, 'at': H.now()})


def _workflow_grants(c, flag):
    """`Agent: owner/name` for each grant with `flag`, a chosen grant's or an All ticked repos tick."""
    return sorted(
        {
            f'{H.actor_name(c, H.bot_actor(bot))}: {name}'
            for key in (STORED[flag], ALL_STORED[flag])
            for bot, names in metadata(c, key).items()
            for name in names or ()
        }
    )


def workflows_waiting(c, flag='run_workflows'):
    """The `Agent: owner/name` grants with `flag` that cannot use it yet, because the installation last said it lacks
    the permission; empty when it has it, nothing is flagged, or no token was asked for since."""
    if metadata(c, STORED[flag] + ':accepted').get('accepted') is not False:
        return []
    return _workflow_grants(c, flag)


def workflows_refused(c, flag='run_workflows'):
    """The grants with `flag` whose last token GitHub refused although the installation reports the permission."""
    saved = metadata(c, STORED[flag] + ':accepted')
    if saved.get('accepted') is not True or not saved.get('refused'):
        return []
    return _workflow_grants(c, flag)


def queue_sync(service, refresh=False):
    """One worker per connection; a burst requests at most one follow-up sync."""
    with service.repository_queue_lock:
        if service.repository_stop.is_set():
            return
        service.repository_sync_wanted = True
        service.repository_refresh_wanted |= refresh
        if service.repository_running:
            return

        def work():
            while True:
                with service.repository_queue_lock:
                    if service.repository_stop.is_set() or not service.repository_sync_wanted:
                        service.repository_running = False
                        return
                    service.repository_sync_wanted = False
                    refresh_now = service.repository_refresh_wanted
                    service.repository_refresh_wanted = False
                try:
                    if refresh_now:
                        service.forget_tokens()
                        with service.lock:
                            service.live.clear()
                        service.installation(refresh=True)
                    result = sync(service)
                    service.repository_sync_failures = 0 if result == 'synced' else 1
                    service.repository_sync_attempt = 0 if result == 'synced' else time.time()
                except Exception:
                    service.repository_sync_failures += 1
                    service.repository_sync_attempt = time.time()
                    logging.getLogger('tico.repositories').warning('Repository refresh failed; retrying later')

        service.repository_running = True
        service.repository_worker = threading.Thread(target=work, daemon=True)
        service.repository_worker.start()


def stop_sync(service):
    service.repository_stop.set()
    if service.repository_worker:
        service.repository_worker.join(timeout=2)


def daily(service):
    if service.repository_running or service.repository_stop.is_set():
        return
    with service.store.read() as c:
        if metadata(c, 'repositories-synced').get('day') == H.now()[:10] and metadata(
            c, 'repositories-reachability-verified'
        ).get('done'):
            return
    delay = 300 if service.repository_sync_failures <= 1 else 3600
    if service.repository_sync_attempt and time.time() - service.repository_sync_attempt < delay:
        return
    queue_sync(service)


def runner_repos(c, runner_id, org):
    result = {}
    sizes = metadata(c, 'repositories-sizes')
    hosted = c.execute(
        "SELECT a.bot FROM assignments a JOIN bots b ON b.id=a.bot WHERE a.runner_id=? AND b.state='active'",
        (runner_id,),
    ).fetchall()
    reads = Reads(c, [row[0] for row in hosted])
    for row in hosted:
        for grant in access(c, row[0], org, reads)['effective']:
            repo = reads.enabled(grant['full_name'])
            if not repo:
                continue
            key = repo['full_name'].lower()
            entry = result.setdefault(key, {**dict(repo), 'bots': [], 'access': 'read'})
            if key in sizes:
                entry['size_kb'] = sizes[key]
            entry['bots'].append(row[0])
            if grant['access'] == 'write':
                entry['access'] = 'write'
    return {'repositories': [result[k] for k in sorted(result)]}


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Grant(Contract):
    full_name: str
    access: Literal['read', 'write'] = 'write'
    # Start, rerun and cancel workflow runs (GitHub Actions: write) on a write grant; None keeps the current setting.
    run_workflows: bool | None = None
    # Create and change workflow files under .github/workflows (GitHub Workflows: write) on a write grant; None keeps
    # the current setting.
    edit_workflows: bool | None = None


class TickedRepo(Contract):
    full_name: str
    run_workflows: bool | None = None
    edit_workflows: bool | None = None


class RepoAccessUpdate(Contract):
    create_repositories: bool | None = None
    # On by default; the Owner or an admin turns it off, only the Owner back on. Left out, the bot keeps what it has.
    create_product_repositories: bool | None = None
    mode: Literal['own', 'all', 'chosen']
    all_access: Literal['read', 'write'] | None = None
    chosen: list[Grant] | None = None
    # All ticked repos' per-repository opt-ins (they apply while it is Write); left out, each keeps what it holds.
    all_repos: list[TickedRepo] | None = None


class RepoUpdate(Contract):
    enabled: bool | None = None
    setup_command: str | None = None

    @field_validator('setup_command')
    @classmethod
    def command_size(cls, value):
        if value is not None and len(value.encode('utf-8')) > 4096:
            raise ValueError('Setup command must fit within 4 KB')
        return value


class RepoSettings(Contract):
    new_bot_default: Literal['own', 'read', 'all']


class RepoClaim(Contract):
    # Slugs or ids; left out, every bot whose repository Tico leaves alone as made by someone else.
    bots: list[str] | None = Field(default=None, max_length=500)


def _human(request, store, change=False):
    with store.read() as c:
        validate_identity(c, request.state.identity)
    return _teammate(request, change)


def _teammate(request, change=False):
    """The person asking, whose sign-in the caller has checked (`validate_identity`)."""
    auth: Auth = request.app.state.auth
    who = request.state.identity
    if who.role not in ('human', 'owner') or (change and who.role != 'owner' and not auth.bot_admin(who)):
        raise Problem(
            'forbidden',
            'Only the owner or an admin changes repository access' if change else 'A teammate may read repositories',
            403,
        )
    return who


def _listing(c, service):
    read_cache.prime_metadata(c, ('repositories-archived', SETTINGS))
    repos = [
        dict(r)
        for r in c.execute(
            'SELECT full_name,enabled,bot_repo,default_branch,setup_command,setup_source,reachable,last_seen_at FROM repositories ORDER BY full_name'
        )
    ]
    archived = metadata(c, 'repositories-archived')
    for r in repos:
        r['archived'] = archived.get(r['full_name'].lower())
        for key in ('enabled', 'bot_repo', 'reachable'):
            r[key] = bool(r[key])
    github_row = service.row(c)
    return {
        'repositories': repos,
        'new_bot_default': new_bot_default(c),
        'github_connected': bool(github_row),
        # An App that was created but never installed cannot reach any repository.
        'github_installed': bool(github_row and github_row['installation_id']),
    }


router = api_routing.router()


@router.get(
    '/api/v2/repositories',
    **api_v2(
        "Repositories",
        "listRepositories",
        "Team repositories",
        "RepositoryList",
        responses={
            "403": error("forbidden: only people read repositories"),
        },
    ),
)
def repo_list(request: Request, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    with store.read_transaction() as c:
        validate_identity(c, request.state.identity)
        _teammate(request)
        return _listing(c, service)


@router.post(
    '/api/v2/repositories/refresh',
    **api_v2(
        "Repositories",
        "refreshRepositories",
        "Refresh from GitHub",
        "RepositoryList",
        responses={
            "403": error("forbidden: only the owner and admins refresh repositories"),
            "502": error("github_repositories: GitHub could not list repositories; retry Refresh"),
        },
    ),
)
@outbound_lane.on(outbound_lane.GITHUB)
def refresh(request: Request, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    _human(request, store, True)
    sync(service)
    with store.read_transaction() as c:
        return _listing(c, service)


@router.post(
    '/api/v2/repositories/claim',
    **api_v2(
        "Repositories",
        "claimBotRepositories",
        "Claim bot repositories made elsewhere",
        "RepositoryClaim",
        description="The Owner or an admin says the bot repositories Tico leaves alone as made by someone else "
        "(Health's Agent history line) are this company's: each is used from now on, as pointing the bot at it in "
        "Settings > Agents would. `bots` limits it to those bots. A repository two bots have as their own is left "
        "(`why: shared`).",
        idempotency=KEYLESS,
    ),
)
def claim_repositories(request: Request, body: RepoClaim, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    who = _human(request, store, True)
    with store.transaction() as c:
        row = service.row(c)
        wanted = None
        if body.bots is not None:
            wanted = set()
            for ref in body.bots:
                found = H.resolve_bot(c, ref)
                if not found:
                    raise Problem('not_found', f'No bot {ref}', 404)
                wanted.add(found['id'])
        return claim(c, row['org'] if row else store.settings.github_owner, who.actor, wanted)


@router.put(
    '/api/v2/repositories/settings',
    **api_v2(
        "Repositories",
        "setRepositoryDefaults",
        "New bot repository default",
        "RepositoryDefaults",
        idempotency=KEYLESS,
        responses={
            "403": error("forbidden: only the owner and admins set the default"),
        },
    ),
)
def settings(request: Request, body: RepoSettings, deps: Injected):
    store = deps.store
    who = _human(request, store, True)
    with store.transaction() as c:
        before = metadata(c, SETTINGS)
        save_metadata(c, SETTINGS, body.model_dump())
        H.event(c, who.actor, 'repositories.changed', 'settings', {'before': before, 'after': body.model_dump()})
    return body.model_dump()


@router.put(
    '/api/v2/repositories/{owner}/{repo}',
    **api_v2(
        "Repositories",
        "updateRepository",
        "Tick or edit a repository",
        "RepositoryRow",
        idempotency=KEYLESS,
        responses={
            "403": error("forbidden: only the owner or an admin changes repository access"),
            "404": error("not_found: no such repository; refresh the list"),
        },
    ),
)
def update(request: Request, owner: str, repo: str, body: RepoUpdate, deps: Injected):
    store = deps.store
    who = _human(request, store, True)
    name = owner + '/' + repo
    with cast('AbstractContextManager[sqlite3.Connection]', store.transaction()) as c:
        before = c.execute('SELECT * FROM repositories WHERE full_name=?', (name,)).fetchone()
        if not before:
            raise Problem('not_found', 'No such repository; refresh the list', 404)
        if body.enabled is not None:
            c.execute('UPDATE repositories SET enabled=? WHERE full_name=?', (int(body.enabled), name))
        if 'setup_command' in body.model_fields_set:
            # A cleared command hands the row back to the repository's tico.json / conductor.json on the next sync.
            command = (body.setup_command or '').strip() or None
            c.execute(
                'UPDATE repositories SET setup_command=?,setup_source=? WHERE full_name=?',
                (command, 'settings' if command else None, name),
            )
        c.execute('UPDATE repositories SET updated_at=? WHERE full_name=?', (H.now(), name))
        after = dict(c.execute('SELECT * FROM repositories WHERE full_name=?', (name,)).fetchone())
        H.event(c, who.actor, 'repositories.changed', name, {'before': dict(before), 'after': after})
        if body.enabled:  # bots on All ticked repos reach it now
            from . import access_requests

            access_requests.settled(c, who, resource_type='repository', resource_id=after['full_name'])
    return after


def _may_change(c, request, bot):
    """(who, may change `bot`'s repositories, why not): Agent Ops in its own run, the owner, an admin, or whoever manages
    the bot while the team lets them give access (`Auth.gives_access`, on `_terms`), and a built-in agent's only by the
    Owner. The PUT and the read's `can_change` both ask this. A bot may read its own (`tico bot repos <itself>`): which
    repositories it can use."""
    auth: Auth = request.app.state.auth
    who = request.state.identity
    validate_identity(c, who)
    # Agent Ops in its own run manages every bot's repositories (`Auth.agent_ops_manages`).
    by_agent_ops = auth.agent_ops_manages(c, who, bot)
    if not by_agent_ops and not (who.role == 'bot' and who.actor == 'bot:' + bot):
        _teammate(request)
    if auth.system_bot(bot) and who.role != 'owner':
        return who, False, 'Only the Owner changes Built-in bots'
    ok = (
        by_agent_ops
        or who.role == 'owner'
        or (who.role == 'human' and (bool(auth.bot_admin(who)) or auth.gives_access(c, who, bot)))
    )
    return who, ok, 'Only the owner or an admin changes repository access'


@router.get(
    '/api/v2/bots/{bot}/repositories',
    **api_v2("Repositories", "getBotRepositories", "Bot repository access", "BotRepositories"),
)
def bot_get(request: Request, bot: str, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    auth: Auth = request.app.state.auth
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get('id', bot)
        who, can_change, _why = _may_change(c, request, bot)
        if who.role != 'bot' and not auth.bot_access(c, who, bot)['see']:
            raise Problem('forbidden', 'This bot is not visible to you', 403)
        row = service.row(c)
        found = access(c, bot, row['org'] if row else store.settings.github_owner)
    found['can_change'] = can_change
    return found


@router.put(
    '/api/v2/bots/{bot}/repositories',
    **api_v2("Repositories", "setBotRepositories", "Set bot repository access", "BotRepositories", idempotency=KEYLESS),
)
def bot_set(request: Request, bot: str, body: RepoAccessUpdate, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    auth: Auth = request.app.state.auth
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get('id', bot)
        who, ok, why = _may_change(c, request, bot)
    if not ok:
        raise Problem('forbidden', why, 403)
    with cast('AbstractContextManager[sqlite3.Connection]', store.transaction()) as c:
        row = service.row(c)
        org = row['org'] if row else store.settings.github_owner
        terms = _terms(c, auth, who, org)
        if not who.task_actor or who.task_actor == 'bot:' + bot:
            return set_access(c, bot, body, org, who.actor, own_click=not who.task_actor, **terms)
        # A bot's turn acting for a person (Agent Ops, the Assistant) may give another bot access with their rights, but
        # taking any away is the person's own call: Agent Ops once set two bots to own, and their product repositories
        # stopped applying with nobody asked. Letting a bot run workflows or edit workflow files, or turning Create
        # product repositories back on, is the person's own click too: Agent Ops puts it on a Confirm card, which runs
        # as their own session.
        # The change is tried as that click would make it first, so what their click could not do (no write
        # access, an admin turning product repositories on) is refused now rather than put on a card.
        before = access(c, bot, org)
        c.execute('SAVEPOINT repo_narrowing')
        try:
            result = {
                **set_access(c, bot, body, org, who.actor, **terms),
                **started(before, access(c, bot, org)),
            }
        except Problem:
            c.execute('ROLLBACK TO repo_narrowing')
            c.execute('RELEASE repo_narrowing')
            raise
        gains = (
            result.get('workflows_started')
            or result.get('workflow_edits_started')
            or result.get('product_creation_started')
        )
        if not needs_card(result):
            c.execute('RELEASE repo_narrowing')
            return result
        c.execute('ROLLBACK TO repo_narrowing')
        c.execute('RELEASE repo_narrowing')
        found = H.bot(c, bot) or {}
        name = found.get('display_name') or found.get('slug') or bot
        propose = getattr(request.app.state, 'agent_ops_propose', None)
        if who.via == 'botops' and propose:
            plain = plain_change(name, before, result)
            return propose(
                c,
                who,
                'PUT',
                '/api/v2/bots/' + bot + '/repositories',
                body.model_dump(exclude_none=True),
                plain[:300],
                what=plain,
            )
        if gains and who.via == 'assistant':
            # The person's Assistant cannot make this change on its words: it is their card in Settings, or one
            # proposed (`tico assistant propose`) for them to confirm.
            raise Problem(
                'confirm_required',
                'That lets a bot run workflows, edit workflow files or create product '
                'repositories: the person confirms it in Settings > General > Repositories',
                403,
            )
        if gains:
            raise Problem(
                'forbidden',
                'Only an Owner or admin lets a bot run workflows, edit workflow files or '
                'create product repositories, themselves in Settings > General > Repositories',
                403,
            )
        raise Problem(
            'forbidden',
            'This takes ' + describe_stopped(result) + ' away from ' + name + '; a person '
            'who manages it makes that change in Settings > General > Repositories',
            403,
        )


def _computer(request, store, service):
    execution: Execution = request.app.state.execution
    who = request.state.identity
    with store.read_transaction() as c:
        validate_identity(c, who)
        if not execution.runner(c, who):
            raise Problem("forbidden", "This computer is no longer registered", 403)
        row = service.row(c)
        return {**runner_repos(c, who.runner_id, row['org'] if row else ''), 'configured': bool(row)}


@router.get('/api/v2/runners/me/repositories')
def computer_get(request: Request, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    who = request.state.identity
    # A bot's turn acting for a person (Agent Ops, the Assistant) is still that bot's turn: its own repositories.
    actor = who.actor if who.role == 'bot' else who.task_actor if str(who.task_actor).startswith('bot:') else ''
    if not actor:
        return _computer(request, store, service)
    with store.read_transaction() as c:
        validate_identity(c, who)
        row = service.row(c)
        bot = H.actor_id(actor)
        reads = Reads(c, [bot])
        grants = access(c, bot, row['org'] if row else store.settings.github_owner, reads)['effective']
        # Any repository row, ticked or not: a bot's own may not be. The IN compares as the NOCASE column does.
        found = reads._rows(
            'SELECT full_name,default_branch,setup_command FROM repositories WHERE full_name IN (',
            [grant['full_name'] for grant in grants],
        )
        repos = {nocase(name): repo for name, repo in found.items()}
        result = []
        for grant in grants:
            repo = repos.get(nocase(grant['full_name']))
            result.append(
                {
                    **(
                        dict(repo)
                        if repo
                        else {'full_name': grant['full_name'], 'default_branch': None, 'setup_command': None}
                    ),
                    'access': grant['access'],
                }
            )
        return {'repositories': result, 'configured': bool(row)}


@router.post('/api/v2/runners/me/repositories/token')
@outbound_lane.on(outbound_lane.GITHUB)
def computer_token(request: Request, deps: Injected):
    store = deps.store
    service: GitHubApp = request.app.state.github_app
    names = [r['full_name'] for r in _computer(request, store, service)['repositories']]
    if not names:
        return {'token': None, 'expires_at': None, 'repositories': []}
    token, expires, names = service.mint_reachable(names, {'contents': 'read', 'metadata': 'read'})  # pyright: ignore[reportAssignmentType] - untyped method: three values without include_cache_status
    repository_health(service)
    return {'token': token, 'expires_at': expires, 'repositories': names}
