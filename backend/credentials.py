"""Encrypted company credentials with explicit human and run-bound bot grants.

A key of an API tool someone may not see (backend/api_tools.py `visible`: an Only listed tool) does not exist for them
here: it is left out of the list, and its reveal, change, grant, revoke and delete answer 404 "Credential not found",
a credential administrator included (`key_hidden`). Runs and computers follow grants alone, as before."""

import base64
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, SecretStr

from . import api_routing
from . import providers, read_cache
from .harnesses import RETIRED_RUNTIMES
from . import tool_access as TA
from . import tool_services
from .auth import validate_identity
from .deps import Injected, of
from .models import Contract, ID
from .store import H, Problem, encode

if TYPE_CHECKING:
    from .store import Store

CONTEXT = {'application': 'tico-credentials'}
# The registry_metadata markers of `python -m backend.manage vault-rotate` (backend/vault_rotate.py): when every secret
# moved to a fresh KMS data key, and when the key files beside the database were checked and deleted.
ROTATED_AT, KEY_FILES_RETIRED = 'vault:rotated-at', 'vault:key-files-retired'


def kms_context(company=''):
    """The KMS encryption context of a company's data key: `company` (TICO_CREDENTIAL_KMS_CONTEXT, a hosted company's
    id) joins the application's, so under a cell's one KMS key one company's access cannot unwrap another's key. KMS
    refuses a decrypt whose context differs from the one the key was wrapped with. Unset: the application's alone, as a
    self-hosted install always had."""
    company = str(company or '').strip()
    return {**CONTEXT, 'company': company} if company else dict(CONTEXT)


def key_files_retired(c):
    """Whether `vault-rotate` finished here: the data key is a fresh KMS one and the key files were deleted (both
    markers). Replication and backups then copy no key file (backend/replication.py keeps the same rule read-only)."""
    try:
        found = c.execute(
            'SELECT COUNT(*) FROM registry_metadata WHERE key IN (?,?)', (ROTATED_AT, KEY_FILES_RETIRED)
        ).fetchone()
    except sqlite3.Error:  # a database from before registry_metadata
        return False
    return bool(found) and found[0] == 2


# A website tool's account (backend/website_tools.py): its sealed value is JSON {"password", "totp"?}. It never reaches a
# run, a computer's environment or a list with a value: only a signed-in person's reveal (the password alone) and the
# browser commands that type it. The 2FA key never leaves this process.
LOGIN = 'login'
# An MCP tool's OAuth sign-in (backend/mcp_connect.py): its tokens are sealed here, never revealed or edited, and reach a
# run only as a proxy token.
OAUTH = 'oauth'
# A secret the server itself uses: sealed here, never listed, granted, revealed or handed to a run (`Vault.row` answers
# 404 for one). The Slack app's tokens (backend/modules/channels/slack/slack_app.py), each Settings > Providers subscription's value
# (backend/model_subscriptions.py), the Tico AI Gateway key and install secret (backend/gateway_connection.py) and the
# Tico company server key (backend/company_server.py).
SERVICE = 'service'
# What a record (a `registry_metadata` value) keeps in place of a secret it holds in a service row (`keep_service`).
KEPT = 'vault:'
# The credentials a run or a watcher may be handed: never a website account, and a sign-in only through the proxy.
RUN_ROWS = (
    "SELECT * FROM credentials WHERE kind NOT IN ('login','service') AND (kind!='oauth' OR tool_id IN "
    "(SELECT id FROM tools WHERE delivery='proxy')) ORDER BY id"
)
# What the delivery decision and a proxy token read of a tool's row (`held_at_read`, tool_proxy.runtime_item).
TOOL_COLUMNS = 'id,name,service,base_url,delivery,audience,kind,mcp_url,auth_template'
# A shared website account available to current and future bots, without releasing its value to their turns.
BOTS = 'bots'
# A grant to every computer, present and future: a model API key or token that signs each computer's model CLI in
# (runner-rs/src/signin.rs `team_model_keys`). Never a bot's: a bot still gets only what is granted to it.
COMPUTERS = 'computers'
# Save a portable model key in a provider pool (backend/model_subscriptions.py).
MODELS_FOR_COMPUTERS = 'Add or replace model keys in Settings > Providers. Choose the key under Paid by on the agent.'
FILE_MIGRATION = 'credential-file-migration-v1'
# 0.2.30 reserved every HUB_ name, so a team's own HUB_ keys (HUB_BUCKET) were left out of v1. v2 adds only those.
HUB_MIGRATION = 'credential-file-migration-v2-hub'


def model_env(name, kind, env=''):
    name = name.strip()
    return env or (name if name in providers.RUNTIME_KEY_NAMES and kind in ('api_key', 'token') else '')


def relationship_model_key(row):
    """Only explicitly granted standalone model keys can sign in the relationship worker."""
    return not row['tool_id'] and row['kind'] in ('api_key', 'token') and row['env'] in providers.RUNTIME_KEY_NAMES


def relationship_has_model_key(c, env):
    explicit = explicitly_granted(c, 'bot:' + H.RELATIONSHIP_WORKER)
    return bool(explicit) and any(
        row['id'] in explicit and relationship_model_key(row)
        for row in c.execute(
            'SELECT id,env,kind,tool_id FROM credentials WHERE env=? AND ciphertext IS NOT NULL', (env,)
        )
    )


def refuse_reserved(env, stored=''):
    """A credential arrives in a bot's turn under its variable; Tico's own and the computer's names are refused, since a
    run given one would lose it (runner-rs/src/env.rs). One stored under such a name before the rule is
    saved, secret and all, once the same save renames its variable."""
    from clients.access_entry import RESERVED_ENV, RESERVED_PREFIXES

    if env and (env in RESERVED_ENV or env.startswith(RESERVED_PREFIXES)):
        if env == stored:
            raise Problem(
                'env',
                f"This credential's variable {env} is a name Tico keeps for itself. Rename the variable "
                f"in the same save (for example {env.removeprefix('TICO_')}) and the change is saved",
                422,
            )
        raise Problem(
            'env',
            f"{env} is a name Tico or the computer uses itself; choose another variable name "
            "(names starting TICO_, DYLD_ or LD_ are reserved)",
            422,
        )


_HUMAN_EMAIL_SQL = 'SELECT email FROM humans WHERE id=?'
_HUMAN_NAMES_SQL = 'SELECT name,email FROM humans'


def administrator(c, who, admins):
    """`admins` is the credential administrators: TICO_CREDENTIAL_ADMINS, which defaults to the owner and the Admins
    (`Auth.sync_access`, unless the owner's rule says the owner alone)."""
    if who.role not in ('owner', 'human'):
        return False
    row = read_cache.one(c, _HUMAN_EMAIL_SQL, (H.actor_id(who.actor),))
    return bool(row and (row['email'] or '').lower() in set(admins))


def require_admin(c, who, admins):
    if not administrator(c, who, admins):
        raise Problem('forbidden', ask_admin_detail(c, admins, 'authorize this change'), 403)


def admin_names(c, admins):
    """Who to ask: the credential administrators' names."""
    rows = read_cache.rows(c, _HUMAN_NAMES_SQL)
    return [r['name'] or r['email'] for r in rows if (r['email'] or '').lower() in set(admins)]


def ask_admin_detail(c, admins, what):
    names = admin_names(c, admins)
    return f'Only a credential administrator can {what}' + ('. Ask ' + ', '.join(names[:3]) if names else '')


def effective_grant(c, credential, subject):
    """`subject`'s active direct grant on the credential, or None."""
    return c.execute(
        'SELECT g.* FROM credential_grants g WHERE g.credential_id=? AND g.subject=? AND g.revoked_at IS NULL',
        (credential, subject),
    ).fetchone()


def grant_level(key, grant):
    """What an effective grant on a key lets its subject do: `read` when the key or the grant is read-only, else
    `read_write`. The one rule a tool's proxy, its access list and the Permissions page read a grant by."""
    return 'read' if key['access_level'] == 'read' or grant['access_level'] == 'read' else 'read_write'


def set_grant_level(c, grant_id, level):
    """Set a grant's level, in the caller's write."""
    c.execute('UPDATE credential_grants SET access_level=? WHERE id=?', (level, grant_id))


def granted(c, subject):
    """The credential ids `subject` uses: its explicit grants (`explicitly_granted`) and, for a bot, the keys of the
    tools it reads by default (backend/default_read.py), which reach its runs as a grant at Read does."""
    from . import default_read, read_cache

    values = read_cache.cache(c)
    key = ("credential_granted", subject)
    if values is not None and key in values:
        return values[key]
    explicit = explicitly_granted(c, subject)
    found = explicit | frozenset(default_read.reads(c, subject, explicit)) if subject.startswith('bot:') else explicit
    if values is not None:
        values[key] = found
    return found


def explicitly_granted(c, subject):
    """The credential ids `subject` holds an effective grant to, in one query: `effective_grant` for each of them.
    The runner endpoints poll every few seconds for every bot, so one query per credential was most of a server's SQL.

    Within a read snapshot the answer is reused: Operations `shared()` asked for `computers` and each
    `computer:<id>` once per runtime.
    """
    from . import read_cache

    values = read_cache.cache(c)
    key = ("credential_granted_explicit", subject)
    if values is not None and key in values:
        return values[key]
    found = frozenset(
        r[0]
        for r in c.execute(
            'SELECT g.credential_id FROM credential_grants g WHERE g.subject=? AND g.revoked_at IS NULL',
            (subject,),
        )
    )
    if values is not None:
        values[key] = found
    return found


def prime_granted(c, subjects):
    """`explicitly_granted` for many subjects in one read per 500, seeded into the snapshot so each later
    `granted(c, subject)` reads no grant again. Outside a snapshot nothing is kept."""
    from . import default_read, read_cache

    subjects = list(subjects)
    values = read_cache.cache(c)
    if values is None:
        return
    default_read.prime_readers(c, subjects)  # each bot's default reads ask whether it is live: one read for all
    wanted = sorted({s for s in subjects if ("credential_granted_explicit", s) not in values})
    found = {s: set() for s in wanted}
    for part in H.chunks(wanted):
        for subject, credential in c.execute(
            f"SELECT g.subject,g.credential_id FROM credential_grants g "
            f"WHERE g.subject IN ({','.join('?' * len(part))}) AND g.revoked_at IS NULL",
            part,
        ):
            found[subject].add(credential)
    for subject in wanted:
        values[("credential_granted_explicit", subject)] = frozenset(found[subject])


def key_hidden(c, who, credential, admins):
    """Whether `credential` is a key of an API tool `who` may not see (backend/api_tools.py `visible`)."""
    from . import api_tools

    return api_tools.key_hidden(c, who, credential, admins)


def require_seen(c, who, credential, admins):
    """A 404, as for a credential that does not exist, when it is a key of a tool `who` may not see."""
    if key_hidden(c, who, credential, admins):
        raise Problem('not_found', 'Credential not found', 404)


def permitted(c, who, credential, admins):
    """Whether `who` may reveal it: an effective grant, or a credential administrator, unless it is a key of a tool they
    may not see (holding a grant on it lets them see that tool)."""
    if who.role in ('human', 'owner', 'bot') and effective_grant(c, credential, who.actor) is not None:
        return True
    return administrator(c, who, admins) and not key_hidden(c, who, credential, admins)


def usable(c, who, credential, admins):
    """Whether `who` may put this credential to use, so that Tico sends its value somewhere for them (a Finance
    connection, backend/modules/finance/finance/store/tico.py `may_use_credential`). It is the rule GET /api/v2/credentials lists by.
    A person may use a credential they may reveal (`permitted`: a grant, or a credential administrator) or one they
    stored for a bot (`owned`), never a key of a tool they may not see. A bot may use what it holds a grant to
    (`effective_grant`), not a default read: the proxy holds those to reads, and this sends the key itself. A website
    login or a service row never counts. Each part reads this credential's own rows by key, never every credential."""
    row = c.execute(
        'SELECT kind,member_stored,created_by,updated_by FROM credentials WHERE id=?', (credential,)
    ).fetchone()
    if row is None or row['kind'] in ('login', 'service'):
        return False
    if who.role == 'bot':
        return effective_grant(c, credential, who.actor) is not None
    if who.role not in ('human', 'owner') or key_hidden(c, who, credential, admins):
        return False
    return permitted(c, who, credential, admins) or _owns(c, who, row)


def signed_in_person(who, *, allow_personal_token=False):
    """A person acting directly, with personal tokens accepted only where explicitly allowed."""
    return who.role in ('human', 'owner') and not (
        who.via
        or (who.via_token and not allow_personal_token)
        or who.attempt_id
        or getattr(who, 'task_actor', '')
        or who.agent
        or getattr(who, 'scope', None)
        or getattr(who, 'support', None)
    )


def may_remove(who, added_by, *, manages=False):
    """Removal rights on a visible credential. Rotation changes the value and leaves its original adder recorded."""
    if manages:
        return True
    if not added_by or added_by != who.actor or who.view:
        return False
    return signed_in_person(who, allow_personal_token=True) or (
        who.role == 'bot' and who.actor.startswith('bot:') and not (who.via or who.task_actor or who.support)
    )


def adder_may_remove(c, who, row, admins, auth):
    """The extra removal right in the vault, where a credential can have a tool or be stored on its own.
    A member-stored credential (`member_stored=1`) keeps its original adder's delete right across rotation unless
    its tool is hidden by an Only-listed audience; a company credential (`member_stored=0`) requires the tool to
    be visible (`api_tools.visible`), so a demoted admin cannot remove company tool keys they can no longer see."""
    from . import api_tools

    if not may_remove(who, row['created_by']):
        return False
    if not row['tool_id']:
        return True
    tool = c.execute('SELECT * FROM tools WHERE id=?', (row['tool_id'],)).fetchone()
    if tool is None:
        return True
    if api_tools.visible(c, who, tool, admins, auth):
        return True
    return bool(row['member_stored']) and api_tools.audience_of(tool) is None


def has_removable_loose_key(c, who):
    """Whether Tools can show an independently stored credential with only its removal action."""
    return (
        may_remove(who, who.actor)
        and c.execute(
            "SELECT 1 FROM credentials WHERE tool_id IS NULL AND created_by=? AND kind NOT IN ('login','service') LIMIT 1",
            (who.actor,),
        ).fetchone()
        is not None
    )


def owned(c, who):
    """The credentials this person stored for a bot they manage (`Vault.write`'s member path) that are still theirs: they
    see their metadata and share them with bots they manage, never their value unless it is also granted to them.
    `created_by` alone is not enough: it names whoever added any credential, an administrator's company credentials too,
    and a person demoted since must not keep those. A value someone else has since saved makes it no longer theirs, and
    the team rule "Members store credentials for their bots" off ends it for everyone. A bot acting as itself owns the
    keys it stored for itself (backend/tool_access.py `_itself`), the same way and whatever the team rule."""
    if not _may_own(c, who):
        return set()
    return {
        r[0]
        for r in c.execute(
            'SELECT id FROM credentials WHERE member_stored=1 AND created_by=? AND updated_by=?', (who.actor, who.actor)
        )
    }


def _may_own(c, who):
    """Whether `who` can own a credential at all (`owned`)."""
    from . import team_rules

    if who.role == 'bot' and not getattr(who, 'via', ''):
        return True
    return who.role in ('human', 'owner') and bool(team_rules.load(c)['members_store_credentials'])


def _owns(c, who, row):
    """`owned`, for one credentials row (member_stored, created_by, updated_by) rather than all of them."""
    mine = bool(row['member_stored']) and row['created_by'] == who.actor and row['updated_by'] == who.actor
    return mine and _may_own(c, who)


def creator(c, who, credential):
    row = c.execute('SELECT member_stored,created_by,updated_by FROM credentials WHERE id=?', (credential,)).fetchone()
    return row is not None and _owns(c, who, row)


def can_open(c, who, admins):
    return administrator(c, who, admins) or (
        who.role in ('human', 'owner')
        and (
            any(
                effective_grant(c, row[0], who.actor)
                for row in c.execute(
                    'SELECT credential_id FROM credential_grants WHERE subject=? AND revoked_at IS NULL', (who.actor,)
                )
            )
            or bool(owned(c, who))
        )
    )


class CredentialWrite(Contract):
    # Password spaces are significant. SecretStr prevents repr/debug output from exposing it.
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=False)
    name: str = Field(min_length=1, max_length=150)
    username: str = Field(default='', max_length=250)
    kind: Literal['api_key', 'password', 'token', 'file', 'connection'] = 'api_key'
    env: str = Field(default='', max_length=100, pattern=r'^$|^[A-Z_][A-Z0-9_]*$')
    secret: SecretStr | None = Field(default=None, max_length=100_000)
    source: str = Field(default='', max_length=500)
    expected_revision: int | None = Field(default=None, ge=1)
    # Agent Ops adding a credential a person asked for in chat, as that person (backend/app.py
    # delegated_identity). Only create and grant take it; reveal, update and revoke never do.
    on_behalf_of: ID | None = None


class CredentialGrant(Contract):
    subject: ID
    on_behalf_of: ID | None = None


class LegacyCredential(Contract):
    env: str = Field(max_length=100, pattern=r'^[A-Z_][A-Z0-9_]*$')
    value: SecretStr = Field(min_length=1, max_length=100_000)
    kind: Literal['api_key', 'file'] = 'api_key'


class CredentialMigration(Contract):
    bot: ID
    credentials: list[LegacyCredential] = Field(default_factory=list, max_length=500)


LOCAL = 'local'  # `credential_keys.kms_key` for a data key kept in a file
KEY_CHECK = b'tico-credential-key-check:v1'  # what the row keeps of a local key: proof of it, never the key
KEY_FILE = 'credential.key'
SEALED = 'sealed:v1:'  # the prefix of a value `CredentialCipher.seal` made
_key_file_lock = threading.Lock()


def _kind(row):
    """A row's kind, or None for a table that has none (granola_connections)."""
    try:
        return row['kind']
    except (IndexError, KeyError):
        return None


def legacy_key(path):
    """A key file an install sealed secrets with before TICO_CREDENTIAL_KMS_KEY was set (github-app.key, and slack.key
    for the move of an older server's row, backend/modules/channels/slack/slack_app.py `_move_old`): its 32 bytes, or None when it is
    absent or not a key. Read only: a read never makes a key file."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return data if len(data) == 32 else None


def open_or_reseal(c, key, legacy_path, nonce, ciphertext, aad, table, where, value, log):
    """Open a row sealed with `key` (the vault's under KMS). One that `key` cannot open but the pre-KMS key file at
    `legacy_path` can was sealed before TICO_CREDENTIAL_KMS_KEY was set: it is opened with that file and re-sealed
    with `key` once, in place, so the next read needs only the vault. Raises what AESGCM raises when neither opens.
    The re-seal is skipped (and tried again on the next read) when this connection cannot write now; it only replaces
    the row it read, so a save in between is never overwritten. Logs the table and the row's name, never a secret."""
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad)
    except Exception:
        old = legacy_key(legacy_path) if legacy_path else None
        if old is None:
            raise
    plain = AESGCM(old).decrypt(nonce, ciphertext, aad)
    fresh = os.urandom(12)
    try:
        c.execute(
            f"UPDATE {table} SET ciphertext=?,nonce=? WHERE {where}=? AND nonce=?",
            (AESGCM(key).encrypt(fresh, plain, aad), fresh, value, nonce),
        )
        log.info(
            "Re-sealed %s %s with the credential vault key (it was sealed with %s before TICO_CREDENTIAL_KMS_KEY "
            "was set)",
            table,
            value,
            Path(legacy_path).name,
        )
    except Exception as exc:
        log.warning(
            "Could not re-seal %s %s with the credential vault key yet (%s); it opens with %s meanwhile",
            table,
            value,
            type(exc).__name__,
            Path(legacy_path).name,
        )
    return plain


SAVES = 'vault-saves:'  # registry_metadata key + service row id: how many times a record has kept that row


def keep_service(c, cipher, cid, name, value, actor, source, at=None, reference=True):
    """`value` sealed in the service row `cid`, made or replaced in place. Returns what a record keeps in its place
    (None with `reference=False`, for a row a table names by id): KEPT and the row's save count, `vault:<n>`. n is one
    more each save and is kept apart from the record and the row (registry_metadata SAVES+cid), so it never comes back
    after a link is forgotten and made again: a caller tells one save from any other (backend/company_server.py
    `_forget`), whatever the clock says, and a demo company built twice comes out the same. It carries nothing of the
    value."""
    at = at or H.now()
    ciphertext, nonce = cipher.encrypt(c, cid, value)
    c.execute(
        "INSERT INTO credentials(id,name,kind,ciphertext,nonce,source,created_at,updated_at,updated_by,created_by) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET ciphertext=excluded.ciphertext,"
        "nonce=excluded.nonce,revision=credentials.revision+1,updated_at=excluded.updated_at,"
        "updated_by=excluded.updated_by WHERE credentials.kind='service'",
        (cid, name, SERVICE, ciphertext, nonce, source, at, at, actor, actor),
    )
    if not reference:
        return None
    found = c.execute('SELECT value FROM registry_metadata WHERE key=?', (SAVES + cid,)).fetchone()
    saves = (int(found[0]) if found and str(found[0]).isdigit() else 0) + 1
    c.execute(
        'INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (SAVES + cid, str(saves)),
    )
    return KEPT + str(saves)


def kept_record(c, key, cids):
    """The `registry_metadata` record `key` (its stored text, None when absent) and the service rows `cids` it keeps
    references to ({id: row}), read in ONE statement. A statement is one snapshot even on a connection outside a
    transaction (`Store.read`), so a save between two reads cannot pair a record (the Gateway's address) with a value
    saved for another one (a newly typed key): the record and its values always come from the same commit."""
    # One arm per row, each a seek by its key whatever the statistics say (an IN list over a small table may scan).
    arms = " UNION ALL SELECT id,NULL,kind,ciphertext,nonce FROM credentials WHERE id=? AND kind='service'" * len(cids)
    found = c.execute(
        'SELECT NULL,value,NULL,NULL,NULL FROM registry_metadata WHERE key=?' + arms, (key, *cids)
    ).fetchall()
    rows = {r[0]: {'id': r[0], 'kind': r[2], 'ciphertext': r[3], 'nonce': r[4]} for r in found if r[0] is not None}
    return next((r[1] for r in found if r[0] is None), None), rows


def open_kept(c, cipher, cid, context, stored, rows):
    """The secret a record keeps for service row `cid`, from `rows` read with the record (`kept_record`): the row's
    value when `stored` is KEPT ('' when the row is gone, as in a dev copy), else, from before D11-11, the value sealed
    in the record itself (`CredentialCipher.seal` under `context`). '' when `stored` is empty."""
    if not stored:
        return ''
    if not stored.startswith(KEPT):
        return cipher.unseal(c, context, stored)
    row = rows.get(cid)
    return cipher.open_service(c, row) if row else ''


def drop_service(c, cid):
    c.execute('DELETE FROM credentials WHERE id=? AND kind=?', (cid, SERVICE))


class CredentialCipher:
    """One AES-256 data key encrypts every credential. With `key_id` (TICO_CREDENTIAL_KMS_KEY) it is an AWS KMS data key and
    only its wrapped form is in the database. Without one it is 32 random bytes in `key_file` (mode 0600, beside the database
    on the server's data volume), generated on first use: the database alone then cannot decrypt a credential."""

    def __init__(self, key_id, kms=None, key_file=None, company=None, access=None):
        """`company` is the KMS encryption context's company (`kms_context`) and `access` the (access key id, secret,
        region) the KMS client is built with. None reads each from the environment (TICO_CREDENTIAL_KMS_CONTEXT,
        TICO_CREDENTIAL_KMS_ACCESS_KEY_ID, _SECRET_ACCESS_KEY, _REGION), as a migration that builds its own cipher from
        TICO_CREDENTIAL_KMS_KEY does; the server's Vault passes its settings'."""
        self.key_id, self.kms, self.key_file = key_id, kms, Path(key_file) if key_file else None
        env = os.environ.get
        self.context = kms_context(env('TICO_CREDENTIAL_KMS_CONTEXT', '') if company is None else company)
        self.access = tuple(
            str(v or '').strip()
            for v in (
                access
                if access is not None
                else (
                    env('TICO_CREDENTIAL_KMS_ACCESS_KEY_ID'),
                    env('TICO_CREDENTIAL_KMS_SECRET_ACCESS_KEY'),
                    env('TICO_CREDENTIAL_KMS_REGION'),
                )
            )
        )
        self.cached = None

    @classmethod
    def for_settings(cls, settings, kms=None):
        """The server's cipher: its KMS key, context and access from `settings`, its key file beside the database."""
        return cls(
            settings.credential_kms_key,
            kms,
            key_file=Path(settings.db_path).parent / KEY_FILE,
            company=getattr(settings, 'credential_kms_context', ''),
            access=(
                getattr(settings, 'credential_kms_access_key_id', ''),
                getattr(settings, 'credential_kms_secret_access_key', ''),
                getattr(settings, 'credential_kms_region', ''),
            ),
        )

    @property
    def configured(self):
        return bool(self.key_id or self.key_file)

    @property
    def storage(self):
        return 'kms' if self.key_id else 'local' if self.key_file else ''

    def file_key(self, create):
        """The local data key; made (once, never overwritten) only when `create` says nothing was ever encrypted with one."""
        path = self.key_file
        with _key_file_lock:
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                if not create:
                    raise Problem(
                        'vault_unavailable',
                        f'The credential key file ({path.name}) is missing from the data volume: '
                        'restore it from the backup that was made with this database',
                        503,
                    ) from None
                path.parent.mkdir(parents=True, exist_ok=True)
                data = os.urandom(32)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as out:
                    out.write(data)
            if len(data) != 32:
                raise Problem('vault_unavailable', f'The credential key file ({path.name}) is not a valid key', 503)
            if path.stat().st_mode & 0o077:
                path.chmod(0o600)
        return data

    def local_key(self, c, row):
        if row and row['kms_key'] != LOCAL:
            raise Problem(
                'vault_unavailable',
                'Credentials here were stored under an AWS KMS key: set TICO_CREDENTIAL_KMS_KEY again',
                503,
            )
        key = self.file_key(create=not row)
        check = hmac.new(key, KEY_CHECK, hashlib.sha256).digest()
        if row and not hmac.compare_digest(bytes(row['wrapped_key']), check):
            raise Problem('vault_unavailable', 'The credential key file does not belong to this database', 503)
        if not row:
            c.execute('INSERT INTO credential_keys VALUES(?,?,?)', ('v1', LOCAL, check))
        return key

    def kms_client(self):
        """The KMS client. With the company's own access key pair it is built with exactly those (a hosted container
        cannot use the host's role), never boto's default chain; half a pair is refused, never filled in from it."""
        if self.kms is None:
            import boto3
            from botocore.config import Config

            key_id, secret, region = (self.access + ('', '', ''))[:3]
            if bool(key_id) != bool(secret):
                raise Problem(
                    'vault_unavailable',
                    'Set both TICO_CREDENTIAL_KMS_ACCESS_KEY_ID and TICO_CREDENTIAL_KMS_SECRET_ACCESS_KEY, or neither',
                    503,
                )
            explicit = {'aws_access_key_id': key_id, 'aws_secret_access_key': secret} if key_id else {}
            # Called inside write transactions: fail in seconds, not botocore's 60 s timeouts and retries.
            self.kms = boto3.client(
                'kms',
                region_name=region or None,
                config=Config(connect_timeout=3, read_timeout=5, retries={'max_attempts': 2}),
                **explicit,
            )
        return self.kms

    def wrap(self, key):
        """`key` wrapped with the configured KMS key under this company's context."""
        return self.kms_client().encrypt(KeyId=self.key_id, Plaintext=key, EncryptionContext=self.context)[
            'CiphertextBlob'
        ]

    def unwrap(self, wrapped, context=None):
        """A data key KMS wrapped under this company's context (or `context`)."""
        return self.kms_client().decrypt(
            KeyId=self.key_id, CiphertextBlob=bytes(wrapped), EncryptionContext=context or self.context
        )['Plaintext']

    def generate(self):
        """A fresh KMS data key under this company's context: (plaintext, wrapped)."""
        made = self.kms_client().generate_data_key(KeyId=self.key_id, KeySpec='AES_256', EncryptionContext=self.context)
        return made['Plaintext'], made['CiphertextBlob']

    def kms_key(self, c, row):
        self.kms_client()
        if row and row['kms_key'] == LOCAL:
            # Credentials saved before a KMS key was set: wrap the same key with KMS, so nothing is re-encrypted.
            key = self.local_key(c, row)
            c.execute("UPDATE credential_keys SET kms_key=?,wrapped_key=? WHERE id='v1'", (self.key_id, self.wrap(key)))
            return key
        if row:
            if row['kms_key'] != self.key_id:
                raise ValueError('Unexpected wrapping key')
            return self.unwrap(row['wrapped_key'])
        key, wrapped = self.generate()
        c.execute('INSERT INTO credential_keys VALUES(?,?,?)', ('v1', self.key_id, wrapped))
        return key

    def key(self, c):
        if not self.configured:
            raise Problem('vault_unavailable', 'Credential encryption is not configured', 503)
        if self.cached is not None:
            return self.cached
        try:
            row = c.execute("SELECT * FROM credential_keys WHERE id='v1'").fetchone()
            key = self.kms_key(c, row) if self.key_id else self.local_key(c, row)
            if len(key) != 32:
                raise ValueError('Invalid data key')
            # Cache only keys already persisted by a previous transaction. A new key must
            # not survive in memory if the surrounding creation transaction rolls back.
            if row:
                self.cached = key
            return key
        except Problem:
            raise
        except Exception:
            raise Problem('vault_unavailable', 'Credential encryption is temporarily unavailable', 503) from None

    def prepare(self, store):
        """Load an existing key before a write; KMS unwrap/rewrap I/O stays outside the store's writer."""
        while self.cached is None:
            with store.read_transaction() as c:
                row = c.execute("SELECT * FROM credential_keys WHERE id='v1'").fetchone()
                if not row:
                    return
                if not self.key_id or row['kms_key'] != LOCAL:
                    self.key(c)
                    return
                key = self.local_key(c, row)
            try:
                wrapped = self.wrap(key)
            except Problem:
                raise
            except Exception:  # noqa: BLE001 - KMS blocked or unreachable: the same clean refusal a read gets
                raise Problem('vault_unavailable', 'Credential encryption is temporarily unavailable', 503) from None
            with store.transaction() as c:
                changed = c.execute(
                    "UPDATE credential_keys SET kms_key=?,wrapped_key=? WHERE id='v1' AND kms_key=? AND wrapped_key=?",
                    (self.key_id, wrapped, row['kms_key'], row['wrapped_key']),
                ).rowcount
            if changed:
                self.cached = key

    def warm(self, store):
        """Unwrap a stored KMS key once at start, outside any transaction, so the first write that needs it does not
        call KMS under the writer. Best effort: a failure is logged and the first use tries again."""
        if not self.key_id or self.cached is not None:
            return
        try:
            with store.read() as c:
                row = c.execute("SELECT kms_key FROM credential_keys WHERE id='v1'").fetchone()
                if row and row['kms_key'] == self.key_id:  # only the read-only unwrap; never make or rewrap here
                    self.key(c)
        except Exception as exc:
            logging.getLogger(__name__).warning("credential key warm-up failed: %s", exc)

    def encrypt(self, c, cid, secret):
        nonce = os.urandom(12)
        return AESGCM(self.key(c)).encrypt(nonce, secret.encode(), ('tico-credential:v1:' + cid).encode()), nonce

    def seal(self, c, context, value):
        """`value` sealed with the vault's data key for one named use (`context`, e.g. "support_tickets:<id>"), as text
        a column keeps: SEALED + base64(nonce + ciphertext). Makes the vault's key on first use, as a credential does."""
        nonce = os.urandom(12)
        sealed = AESGCM(self.key(c)).encrypt(nonce, value.encode(), b'tico-sealed:v1:' + context.encode())
        return SEALED + base64.b64encode(nonce + sealed).decode()

    def unseal(self, c, context, stored):
        """What `seal` sealed. A value without the SEALED prefix is plaintext kept before sealing: returned as it is."""
        if not stored or not stored.startswith(SEALED):
            return stored
        try:
            blob = base64.b64decode(stored[len(SEALED) :])
            return AESGCM(self.key(c)).decrypt(blob[:12], blob[12:], b'tico-sealed:v1:' + context.encode()).decode()
        except Problem:
            raise
        except Exception:
            raise Problem('vault_unavailable', 'A stored secret could not be decrypted', 503) from None

    def decrypt(self, c, row):
        """A credential's sealed value. Never a service row's (404, as if it were absent): those open only through
        `open_service`, so no caller that picks a credential by id can reach the server's own secrets."""
        if _kind(row) == SERVICE:
            raise Problem('not_found', 'Credential not found', 404)
        return self._open(c, row)

    def open_service(self, c, row):
        """A service row's sealed value (the Slack app's tokens, backend/modules/channels/slack/slack_app.py), and nothing else's."""
        if _kind(row) != SERVICE:
            raise Problem('not_found', 'Credential not found', 404)
        return self._open(c, row)

    def _open(self, c, row):
        try:
            return (
                AESGCM(self.key(c))
                .decrypt(row['nonce'], row['ciphertext'], ('tico-credential:v1:' + row['id']).encode())
                .decode()
            )
        except Problem:
            raise
        except Exception:
            raise Problem('vault_unavailable', 'This credential could not be decrypted', 503) from None


class Vault:
    def __init__(self, store, cipher=None, auth=None):
        self.store, self.auth = store, auth
        # The app's Onboarding, set by `wire`: a key given to the Assistant may start its hand-off.
        self.first_run = None
        self.cipher = cipher or CredentialCipher.for_settings(store.settings)

    @property
    def configured(self):
        return self.cipher.configured

    @property
    def admins(self):
        return self.store.settings.credential_admins

    def admins_now(self, c):
        """The credential administrators in force, read in `c`: a request's own (`Auth.sync_access`, which adopts a
        transfer or a change to the Admins) with the app's sign-in, else the same rule from the database
        (backend/auth.py `credential_admins`), never the settings a worker was started with."""
        from . import auth

        if self.auth is not None:
            self.auth.sync_access(c)
            return self.admins
        return auth.credential_admins(c, self.store.settings)

    def change(self, who, operation, key, body, authorize, fn):
        if not key or len(key) > 200:
            raise Problem('idempotency_key', 'Provide an Idempotency-Key', 422)
        with self.store.transaction() as c:
            validate_identity(c, who)
            authorize(c, who)
            # Keyed fingerprint: neither a plaintext secret nor an offline password-guessing
            # hash enters the mutation receipt. Responses here contain only metadata.
            payload = body.model_dump()
            if isinstance(payload.get('secret'), SecretStr):
                payload['secret'] = payload['secret'].get_secret_value()
            fingerprint = hmac.new(
                self.cipher.key(c), b'tico-request:v1:' + encode(payload).encode(), hashlib.sha256
            ).hexdigest()
            old = c.execute(
                'SELECT request_hash,response FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?',
                (who.actor, operation, key),
            ).fetchone()
            if old:
                if not hmac.compare_digest(old['request_hash'], fingerprint):
                    raise Problem(
                        'idempotency_conflict', 'This request key was already used for different content', 409
                    )
                return json.loads(old['response'])
            result = fn(c)
            c.execute(
                'INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)',
                (who.actor, operation, key, fingerprint, encode(result), H.now()),
            )
            return result

    @staticmethod
    def row(c, cid):
        row = c.execute('SELECT * FROM credentials WHERE id=? AND kind!=?', (cid, SERVICE)).fetchone()
        if not row:
            raise Problem('not_found', 'Credential not found', 404)
        return row

    def open_login(self, c, row):
        """A login's sealed value: {"password", "totp"} (totp '' when it has none). Raises 503 vault_unavailable, never
        the value, when it is not the JSON a website tool stored."""
        plain = self.cipher.decrypt(c, row)
        try:
            value = json.loads(plain)
        except ValueError:
            value = None
        if not isinstance(value, dict) or not isinstance(value.get('password'), str):
            raise Problem('vault_unavailable', 'This account could not be decrypted', 503)
        return {'password': value['password'], 'totp': str(value.get('totp') or '')}

    @staticmethod
    def brief(row):
        return {
            k: row[k]
            for k in (
                'id',
                'name',
                'username',
                'kind',
                'env',
                'preview',
                'source',
                'revision',
                'created_at',
                'updated_at',
            )
        } | {
            'stored': row['ciphertext'] is not None,
            'env': model_env(row['name'], row['kind'], row['env']),
            'added_by': row['created_by'],
        }

    def write(self, c, who, body, cid=None, for_bot=None):
        """`for_bot`: storing it for that bot (backend/credential_cards.py `store_for_bot`), which a member who manages the bot
        may do too, and the bot itself for its own key, for a new credential or one they stored themselves
        (backend/tool_access.py STORE); everything else is an administrator's."""
        member = bool(
            for_bot
            and not TA.admin(c, who, self.admins)
            and TA.may_change_access(
                c, who, TA.key(cid), 'bot:' + for_bot, TA.STORE, admins=self.admins, auth=self.auth
            )
        )
        if not member:
            TA.require(c, who, TA.key(), action=TA.EDIT if cid else TA.CREATE, admins=self.admins, auth=self.auth)
        if cid:
            TA.person_only(c, who, TA.key(cid))  # Rule P, on the key itself
        if cid and who.role in ('human', 'owner', 'bot'):
            require_seen(c, who, cid, self.admins)
        old = self.row(c, cid) if cid else None
        if old and old['kind'] == LOGIN:
            raise Problem(
                'website_account', "This is a website account; use Replace login on its website tool in Tools.", 409
            )
        if old and old['kind'] == OAUTH:
            raise Problem('sign_in', 'This is a sign-in; sign in again on its tool in Tools.', 409)
        if old and body.expected_revision != old['revision']:
            raise Problem('version_conflict', 'Credential changed; refresh before saving', 409)
        if not old and body.expected_revision is not None:
            raise Problem('version_conflict', 'New credentials have no previous revision', 409)
        cid, now = cid or H.new_id(), H.now()
        ciphertext, nonce, preview = (old['ciphertext'], old['nonce'], old['preview']) if old else (None, None, '')
        secret = body.secret.get_secret_value() if body.secret is not None else None
        if secret is not None:
            if not secret:
                raise Problem('credential', 'Enter a nonempty password or key', 422)
            ciphertext, nonce = self.cipher.encrypt(c, cid, secret)
            preview = (
                secret[:3] + '…' + secret[-3:] if body.kind in ('api_key', 'token') and len(secret) >= 12 else '••••••'
            )
        if old and body.kind != old['kind'] and secret is None:
            # A password must never retain a previous API-key preview after a kind change.
            preview = '••••••' if ciphertext is not None else ''
        name = body.name.strip()
        if not name:
            raise Problem('credential', 'Enter a credential name', 422)
        refuse_reserved(model_env(name, body.kind, body.env), old['env'] if old else '')
        # `member_stored` is set once, on insert: only a credential a member stored for their bot is ever theirs (`owned`).
        c.execute(
            'INSERT INTO credentials(id,name,username,kind,env,preview,ciphertext,nonce,source,created_at,updated_at,updated_by,'
            'created_by,member_stored) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username,'
            'kind=excluded.kind,env=excluded.env,preview=excluded.preview,ciphertext=excluded.ciphertext,nonce=excluded.nonce,'
            'source=excluded.source,revision=credentials.revision+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by',
            (
                cid,
                name,
                body.username,
                body.kind,
                model_env(name, body.kind, body.env),
                preview,
                ciphertext,
                nonce,
                body.source,
                now,
                now,
                who.actor,
                who.actor,
                int(member),
            ),
        )
        H.event(
            c,
            who.actor,
            'credential.updated' if old else 'credential.created',
            cid,
            {'secret_changed': secret is not None},
        )
        from . import api_tools, key_grants

        if body.source == 'tools-chat' and secret is not None:
            key_grants.drop_owner(
                c, who, cid
            )  # the Tools owner never holds a key dropped in its chat, Replace included
        api_tools.ensure_tool(c, who, cid, value=secret)  # a tool's key shows on Tools however it was stored
        row = self.row(c, cid)
        if old and secret is not None and self.first_run is not None:
            # A bot given this credential before it had a value holds a key from now on.
            bot = self.first_run.settings.assistant_bot
            if effective_grant(c, cid, 'bot:' + bot):
                self.first_run.key_granted(c, who, bot, row['env'])
        return self.brief(row)

    def grant(self, c, who, cid, subject):
        row = self.row(c, cid)
        if subject.startswith('bot:'):
            subject = 'bot:' + (H.resolve_bot(c, subject) or {}).get('id', H.actor_id(subject))
        if row['kind'] == LOGIN:
            # A shared website account goes to selected teammates or all bots, never every computer.
            if row['holder']:
                raise Problem(
                    'own_account',
                    'This account belongs to its holder alone; add a shared account to grant someone else access.',
                    409,
                )
            # A group, too: every person and bot in it uses the account (backend/website_tools.py `_grant`); and All
            # bots (BOTS), every non-archived bot now and later.
            if subject != BOTS and not subject.startswith(('human:', 'bot:', 'group:')):
                raise Problem('subject', 'Choose a registered person, bot or group.', 422)
        elif subject.startswith('group:'):
            # Groups take a website login only: never an API key or any other credential.
            raise Problem('subject', 'Choose a registered person or bot.', 422)
        # One rule (backend/tool_access.py): Owner/Admins grant any company credential; members grant only
        # credentials they added to bots they manage.
        TA.require(c, who, TA.key(cid), subject, TA.GRANT, admins=self.admins, auth=self.auth)
        inferred = model_env(row['name'], row['kind'], row['env'])
        if (
            subject.startswith('bot:')
            and subject != 'bot:' + H.RELATIONSHIP_WORKER
            and row['kind'] in ('api_key', 'token')
            and not row['tool_id']
            and inferred in providers.MODEL_KEY_NAMES
        ):
            raise Problem('subject', "Choose the key as the agent's Paid by in Settings > Agents", 422)
        if inferred and not row['env']:
            # Older name-only model keys gain a variable only when someone grants them.
            c.execute(
                'UPDATE credentials SET env=?,revision=revision+1,updated_at=?,updated_by=? WHERE id=?',
                (inferred, H.now(), who.actor, cid),
            )
            row = self.row(c, cid)
        if subject == BOTS:
            exists = row['kind'] == LOGIN
        elif subject == COMPUTERS:
            raise Problem('subject', MODELS_FOR_COMPUTERS, 422)
        elif subject.startswith('human:'):
            exists = c.execute('SELECT 1 FROM humans WHERE id=?', (H.actor_id(subject),)).fetchone()
        elif subject.startswith('bot:'):
            exists = c.execute('SELECT 1 FROM bots WHERE id=?', (H.actor_id(subject),)).fetchone()
        elif subject.startswith('group:'):
            from . import views

            exists = H.actor_id(subject) in (views.roster(c, shared=True).get('org_groups') or {})
        else:
            exists = None
        if not exists:
            raise Problem('subject', 'Choose a registered person or bot', 422)
        old = effective_grant(c, cid, subject)
        if old:
            return {'id': old['id'], 'subject': subject, 'credential': row['name'], 'env': row['env']}
        if subject.startswith('bot:'):
            refuse_reserved(row['env'])
        if subject.startswith('bot:') and row['env']:
            # A run gets one value per variable: a bot with another credential under the same name must give it up first.
            for other in c.execute(
                'SELECT id,name FROM credentials WHERE env=? AND id!=? AND ciphertext IS NOT NULL', (row['env'], cid)
            ):
                held = effective_grant(c, other['id'], subject)
                if held:
                    bot = (H.bot(c, H.actor_id(subject)) or {}).get('slug') or H.actor_id(subject)
                    if key_hidden(c, who, other['id'], self.admins):
                        # A key of a tool this person may not see is never named, nor is its variable or that one
                        # exists: a refusal that says no more than that the owner (who sees every tool) must do it.
                        raise Problem('grant_refused', f"You can't give {bot} this credential. Ask the owner", 409)
                    ask = (
                        ''
                        if TA.may_change_access(
                            c, who, TA.key(other['id'], held), action=TA.REVOKE, admins=self.admins, auth=self.auth
                        )
                        else ' ' + ask_admin_detail(c, self.admins, f"take {other['name']} away from {bot}")
                    )
                    raise Problem(
                        'env_in_use',
                        f"{bot} already gets {row['env']} from the credential {other['name']}, and a run "
                        f"takes one value per variable. Take {other['name']} away from {bot} in Library > Apps "
                        'first, then try again.' + ask,
                        409,
                    )
        gid = H.new_id()
        c.execute(
            'INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) '
            "VALUES(?,?,?,?,?,'read_write')",
            (gid, cid, subject, who.actor, H.now()),
        )
        H.event(c, who.actor, 'credential.granted', cid, {'grant': gid, 'subject': subject})
        if subject.startswith('bot:') and row['env']:
            # A task waiting for this variable on its reconnect card goes on (backend/reconnects.py).
            from . import reconnects

            reconnects.secret_stored(c, H.actor_id(subject), row['env'])
        if subject.startswith('bot:'):
            # An access request this grant answers closes itself (backend/access_requests.py).
            from . import access_requests

            access_requests.settled(c, who, subject=subject)
            if self.first_run is not None:
                self.first_run.key_granted(c, who, H.actor_id(subject), row['env'])
        return {'id': gid, 'subject': subject, 'credential': row['name'], 'env': row['env']}

    def reveal_login(self, c, who, row):
        """A website account's password, to a signed-in person who uses it (its holder or a grant) or a credential
        administrator: never a bot, a run, an agent or personal token, Agent Ops or the Assistant. Never the 2FA key."""
        cid = row['id']
        if not signed_in_person(who):
            raise Problem(
                'forbidden', 'Ask a person with account access to reveal the password while signed in to Tico.', 403
            )
        require_seen(c, who, cid, self.admins)
        from . import website_tools

        if not (
            row['holder'] == who.actor
            or (not row['holder'] and website_tools.can_use(c, who.actor, row))
            or administrator(c, who, self.admins)
        ):
            raise Problem(
                'forbidden', 'You do not have access to this account; ask a credential administrator to share it.', 403
            )
        if row['ciphertext'] is None:
            raise Problem(
                'not_connected',
                'This account has no stored password; ask its holder or a credential administrator to replace the login.',
                409,
            )
        if not row['has_password']:
            raise Problem('no_password', 'This account has no password; add one with Replace login.', 409)
        website_tools.spend(cid)  # the same 20 an hour as fill, copy and code (429 slow_down)
        value = self.open_login(c, row)['password']
        H.event(c, who.actor, 'credential.revealed', cid, {'kind': LOGIN})
        return {'id': cid, 'value': value}

    def reveal(self, c, who, cid):
        validate_identity(c, who)
        found = c.execute('SELECT * FROM credentials WHERE id=?', (cid,)).fetchone()
        if found is not None and found['kind'] == LOGIN:
            return self.reveal_login(c, who, found)
        if found is not None and found['kind'] == OAUTH:
            raise Problem('forbidden', 'A sign-in is never shown: its tokens stay with Tico', 403)
        if who.role in ('human', 'owner', 'bot') and effective_grant(c, cid, who.actor) is None:
            require_seen(c, who, cid, self.admins)
        if not permitted(c, who, cid, self.admins):
            raise Problem('forbidden', 'You do not have access to this credential', 403)
        if found is not None and found['tool_id'] and not signed_in_person(who):
            # A key whose tool is reached through the proxy stays here: a run has a proxy token for it, and an agent
            # (a bot, or the Assistant or Agent Ops with a person's rights, confirmed or not) never sees the value; only
            # a person signed in themselves does.
            tool = c.execute('SELECT * FROM tools WHERE id=?', (found['tool_id'],)).fetchone()
            proxied = {tool['id']: tool} if tool is not None and tool['delivery'] == 'proxy' else {}
            through, way = held_at_read(c, proxied, found, who.actor, self.cipher)
            if through is not None or way == 'skip':
                raise Problem(
                    'proxied_key', 'This key stays with Tico: the run reaches its tool through the proxy', 403
                )
        row = self.row(c, cid)
        if row['ciphertext'] is None:
            raise Problem('not_connected', 'This connection has no stored password or key', 409)
        value = self.cipher.decrypt(c, row)
        record_use(
            c, who.actor, 'credential.revealed', cid, {'attempt': who.attempt_id or None}, windowed=bool(who.attempt_id)
        )
        return {'id': cid, 'value': value}


# A credential is used when a bot's run receives it or its computer is sent it; a person revealing it is not a use.
# credential_uses has one row per (credential, actor, bot) with two times: `at`, the newest use (last_used reads it),
# and `logged`, when an event row was last written for that pair. A repeat (`windowed`) writes no event while the pair's
# `logged` is within USE_WINDOW, so a pair in use writes at least one row an hour (a run that reads its credentials once
# per attempt, or a watcher re-sending every few minutes, does not write one row per read). Reveals by a person, reveals
# with no attempt, and computer sends by model key always write one.
USE_WINDOW = 3600


def record_use(c, actor, action, cid, detail, windowed):
    """Record one use of a credential: its audit row when the pair's last logged row is older than USE_WINDOW (or the
    use is not `windowed`), and the pair's newest-use time. A person's reveal is never a use."""
    if actor.startswith('human:'):
        H.event(c, actor, action, cid, detail)
        return
    now = H.now()
    by = detail.get('bot') or (actor[4:] if actor.startswith('bot:') else '')
    last = c.execute(
        'SELECT logged_at FROM credential_uses WHERE credential_id=? AND actor=? AND bot=?', (cid, actor, by)
    ).fetchone()
    write = (not windowed) or last is None or (last['logged_at'] or '') < H.shift(now, seconds=-USE_WINDOW)
    if write:
        H.event(c, actor, action, cid, detail)
    c.execute(
        'INSERT INTO credential_uses(credential_id,actor,bot,used_at,logged_at) VALUES(?,?,?,?,?) '
        'ON CONFLICT(credential_id,actor,bot) DO UPDATE SET used_at=excluded.used_at,logged_at=excluded.logged_at',
        (cid, actor, by, now, now if write else last['logged_at']),
    )


def last_used(c, cid):
    """`last_used_at` (when) and `last_used_by` (the bot's slug; empty when a computer took it for no one bot, a model
    key) for Tools: the newest use of the credential, from credential_uses."""
    row = c.execute(
        'SELECT used_at,bot FROM credential_uses WHERE credential_id=? ORDER BY used_at DESC LIMIT 1', (cid,)
    ).fetchone()
    if not row:
        return {'last_used_at': None, 'last_used_by': ''}
    return {
        'last_used_at': row['used_at'],
        'last_used_by': (H.bot(c, row['bot']) or {}).get('slug') or row['bot'] or '',
    }


def last_used_each(c, cids):
    """{credential id: `last_used`} for many credentials in one read, each newest use picked through its own
    (credential, time) index. A credential never used is left out."""
    slugs = {b['id']: b['slug'] for b in H.bot_roster(c)}
    return {
        row['credential_id']: {
            'last_used_at': row['used_at'],
            'last_used_by': slugs.get(H.actor_id(row['bot'])) or row['bot'] or '',
        }
        for row in c.execute(
            'SELECT u.credential_id,u.used_at,u.bot FROM json_each(?) t JOIN credential_uses u ON u.rowid='
            '(SELECT n.rowid FROM credential_uses n WHERE n.credential_id=t.value ORDER BY n.used_at DESC LIMIT 1)',
            (json.dumps(cids),),
        )
    }


def same_value(c, cipher, env, value):
    """The id of the oldest stored credential under `env` holding exactly `value`, for the computer file migration to
    share by grant instead of storing a copy; None when there is none. Not a login, not a key of an Only listed tool
    (whoever runs the migration may not see that tool), and not a key on the proxy: the bot used the value itself from
    its file (an MCP header, an SDK), and a proxy token in its place would break that. The value is only compared,
    never logged or returned."""
    rows = c.execute(
        'SELECT v.* FROM credentials v LEFT JOIN tools t ON t.id=v.tool_id '
        "WHERE v.env=? AND v.kind!='login' AND v.ciphertext IS NOT NULL AND t.audience IS NULL "
        "AND (t.id IS NULL OR t.delivery='computer') "
        'ORDER BY v.created_at,v.id',
        (env,),
    ).fetchall()
    for row in rows:
        try:
            held = cipher.decrypt(c, row)
        except Problem:
            continue  # a row this key cannot open is never a match
        if hmac.compare_digest(held.encode(), value.encode()):
            return row['id']
    return None


# `held_at_read`'s cipher for a reader that cannot open values (the report): where the id check would decide, `unknown`.
UNREAD = object()


class _OpenOnce:
    """The vault's cipher for one request, opening each stored value once: `held_at_read` reads an id-like key's value
    to decide, and its delivery sends that same value. Kept by its ciphertext, so a key replaced since is opened again."""

    def __init__(self, cipher):
        self.cipher, self.opened = cipher, {}

    def decrypt(self, c, row):
        key = row['id'], row['ciphertext']
        if key not in self.opened:
            self.opened[key] = self.cipher.decrypt(c, row)
        return self.opened[key]


def _tools_of(c, rows, proxied):
    """{tool id: its row} for the tools of these keys, read together. The keys and grants `api_tools.computer_way` asks
    of a write key's tool are read into the snapshot too, so `held_at_read` for each key reads none of them again."""
    from . import api_tools

    wanted = {row['tool_id'] for row in rows if row['tool_id']}
    tools = {tid: proxied[tid] for tid in wanted if tid in proxied}
    for part in H.chunks(sorted(wanted - tools.keys())):
        marks = ','.join('?' * len(part))
        tools.update((t['id'], t) for t in c.execute(f'SELECT {TOOL_COLUMNS} FROM tools WHERE id IN ({marks})', part))
    write = {row['tool_id'] for row in rows if row['access_level'] != 'read'}
    api_tools.prime_tools(c, [tool for tid, tool in tools.items() if tid in write])
    return tools


def held_at_read(c, proxied, row, subject, cipher=None, *, tools=None):
    """The one decision on how a held key reaches a run, which the runtime, a reveal, Rules › Links and the report all
    follow: (tool row or None, way), the tool when the run gets a proxy token for it. In order:
    - for a Read and write key of an ads, payments or CRM tool (backend/api_tools.py `proxy_policy`), ahead of anything
      else, the tool's own delivery included: a holder at Read with a Read key gets that key alone (`skip`); then
      `proxy` takes it through the proxy, and `direct` (Google Ads, or no address the proxy can call) hands it as it is
      to a holder at Read and write only, never to one at Read (`skip`); a Read key of a `direct` tool goes as it is;
    - an id stored as a key (`tool_settings.is_setting`: its name and its value both say id, POSTHOG_PROJECT_ID,
      TWILIO_ACCOUNT_SID) goes as its value: a bot sends it as it is, in a path or as a username;
    - a proxied tool's key: a proxy token;
    - else `computer_way`: as it is, or a proxy token when `subject` holds a Read and write key at Read only and the
      proxy can hold it to reads; way `skip`: a read key of the same tool goes instead.
    `tools`: the rows of every key's tool, when the caller read them together (`_tools_of`)."""
    from . import api_tools

    tool = proxied.get(row['tool_id']) if row['tool_id'] else None
    if tool is None and row['tool_id']:
        tool = (
            tools.get(row['tool_id'])
            if tools is not None
            else c.execute('SELECT * FROM tools WHERE id=?', (row['tool_id'],)).fetchone()
        )
    policy = api_tools.proxy_policy(tool) if tool is not None else None
    if policy is not None and row['access_level'] == 'read_write':
        # A holder at Read with a Read key gets that key alone, first; then the policy. Where its write keys go as
        # they are (`direct`), a holder at Read with no Read key gets none: never the raw write key.
        way = api_tools.computer_way(c, row, subject, tool)
        if way == 'skip' or (policy == 'direct' and way != 'key'):
            return None, 'skip'
        return (tool, 'proxy') if policy == 'proxy' else (None, 'key')
    if policy == 'direct':
        return None, 'key'
    known = cipher is UNREAD and bool(row['tool_id']) and _known_name(row['env'])
    if cipher is not None and cipher is not UNREAD and _is_id(c, cipher, row):
        return None, 'key'
    if row['tool_id'] in proxied:
        found = tool, 'proxy'
    else:
        way = api_tools.computer_way(c, row, subject, tool)
        found = (tool, way) if way == 'proxy' else (None, way)
    # Unread, an id-like name decides only where the key would go through the proxy: an id goes as it is instead.
    return (None, 'unknown') if known and found[0] is not None else found


def _known_name(env):
    from . import tool_settings

    return tool_settings.known_name(env)


def writes_by_proxy(tool):
    """Whether this tool's write keys reach runs only through the proxy, at the tool's level (no holder read): the
    decision's first steps, the write-key policy, else the tool's own delivery. What Rules › Links reads."""
    from . import api_tools

    policy = api_tools.proxy_policy(tool)
    return policy == 'proxy' or (policy is None and tool['delivery'] == 'proxy')


def _is_id(c, cipher, row):
    from . import tool_settings

    if not row['tool_id'] or not tool_settings.known_name(row['env']):
        return False
    try:
        return tool_settings.is_setting(row['env'], cipher.decrypt(c, row))
    except Problem:
        return False


@dataclass(frozen=True)
class Services:
    """What the credential routes keep from where their old install stood: the app's Vault, built there, and create_app's
    delegated-identity check and card proposer (either may be None)."""

    vault: Vault
    delegate: Callable[..., Any] | None
    propose: Callable[..., Any] | None


def wire(
    app: FastAPI, store: Store, delegate: Callable[..., Any] | None = None, propose: Callable[..., Any] | None = None
) -> None:
    """The app's Vault, made here once (app.state.vault and the store's credential_vault), and the routes' Services."""
    vault = app.state.vault = Vault(store, auth=getattr(app.state, 'auth', None))
    vault.first_run = getattr(app.state, 'onboarding', None)
    store.credential_vault = vault  # pyright: ignore[reportAttributeAccessIssue] - set on the Store here, as the old install did
    app.state.credentials_services = Services(vault=vault, delegate=delegate, propose=propose)


def _services(request: Request) -> Services:
    services: Services = request.app.state.credentials_services
    return services


router = api_routing.router()


def _migration_runner(c, who):
    if (
        who.role != 'runner'
        or not c.execute('SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL', (who.runner_id,)).fetchone()
    ):
        raise Problem('forbidden', 'Only a registered Computer may migrate its bots\' credentials', 403)


@router.get('/api/v2/runner-credential-migration')
def pending_migration(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        _migration_runner(c, who)
        pending = set(
            json.loads(c.execute('SELECT value FROM registry_metadata WHERE key=?', (FILE_MIGRATION,)).fetchone()[0])
        )
        row = c.execute('SELECT value FROM registry_metadata WHERE key=?', (HUB_MIGRATION,)).fetchone()
        pending |= set(json.loads(row[0])) if row else set()
        return {
            'bots': [
                r[0]
                for r in c.execute('SELECT bot FROM assignments WHERE runner_id=?', (who.runner_id,))
                if r[0] in pending
            ]
        }


@router.get('/api/v2/runner-credential-grants')
def runner_grants(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    # One snapshot, so the company-wide reads (the default-read tools and their keys, each key's tool, the bots'
    # grants) are read once for all of the computer's bots, not once per bot (backend/read_cache.py).
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        _migration_runner(c, who)
        bots = {r[0]: [] for r in c.execute('SELECT bot FROM assignments WHERE runner_id=?', (who.runner_id,))}
        stored = c.execute(
            "SELECT id,env,kind,tool_id FROM credentials WHERE ciphertext IS NOT NULL AND env!='' AND kind!='login'"
        ).fetchall()
        from . import tool_settings

        prime_granted(c, ['bot:' + bot for bot in bots])
        helds = [granted(c, 'bot:' + bot) for bot in bots]
        for (bot, names), held, settings in zip(bots.items(), helds, tool_settings.names_each(c, helds), strict=True):
            if bot == H.RELATIONSHIP_WORKER:
                explicit = explicitly_granted(c, 'bot:' + bot)
                names.extend(r['env'] for r in stored if r['id'] in explicit and relationship_model_key(r))
                continue
            names.extend(r['env'] for r in stored if r['id'] in held)
            names.extend(n for n in settings if n not in names)
        return {'bots': bots}


@router.post('/api/v2/runner-credential-migration')
def migrate_credentials(request: Request, body: CredentialMigration, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    from clients.access_entry import RESERVED_ENV, RESERVED_PREFIXES

    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        _migration_runner(c, who)
        bot = (H.resolve_bot(c, body.bot) or {}).get('id', body.bot)
        if not c.execute('SELECT 1 FROM assignments WHERE runner_id=? AND bot=?', (who.runner_id, bot)).fetchone():
            raise Problem('forbidden', 'That bot is not on this Computer', 403)
        pending = json.loads(
            c.execute('SELECT value FROM registry_metadata WHERE key=?', (FILE_MIGRATION,)).fetchone()[0]
        )
        row = c.execute('SELECT value FROM registry_metadata WHERE key=?', (HUB_MIGRATION,)).fetchone()
        hub_pending = json.loads(row[0]) if row else []
        if bot not in pending and bot not in hub_pending:
            return {'migrated': True}
        first = bot in pending
        subject = 'bot:' + bot
        # The keys come from files on this Computer, so its owner brought them over: they are its adder and may
        # remove it, the same as a key they added by hand. The grant and event still name the Computer.
        owner = c.execute('SELECT owner_id FROM runners WHERE id=?', (who.runner_id,)).fetchone()
        adder = 'human:' + owner[0] if owner and owner[0] else None
        label = (H.bot(c, bot) or {}).get('slug') or bot
        from . import api_tools, tool_settings

        def keep(item):
            """The variable as a key the bot is granted: one credential per value, shared by grant."""
            value, gid, now = item.value.get_secret_value(), H.new_id(), H.now()
            # Bots on one computer often hold the same value (one Slack token, one AWS profile): it becomes ONE
            # credential, shared by grant, never a copy per bot. Never on a key of an Only listed tool.
            shared = same_value(c, vault.cipher, item.env, value)
            if shared:
                c.execute(
                    'INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,?,?)',
                    (gid, shared, subject, who.actor, now),
                )
                H.event(
                    c,
                    who.actor,
                    'credential.migrated',
                    shared,
                    {'env': item.env, 'bot': bot, 'grant': gid, 'shared': True},
                )
                api_tools.ensure_tool(c, who, shared, from_computer=True, value=value)
                return
            cid = H.new_id()
            ciphertext, nonce = vault.cipher.encrypt(c, cid, value)
            taken = c.execute('SELECT 1 FROM credentials WHERE name=?', (item.env,)).fetchone()
            c.execute(
                'INSERT INTO credentials(id,name,kind,env,preview,ciphertext,nonce,source,created_at,updated_at,updated_by,'
                'created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    cid,
                    f'{item.env} ({label})' if taken else item.env,
                    item.kind,
                    item.env,
                    '••••••',
                    ciphertext,
                    nonce,
                    'Computer migration',
                    now,
                    now,
                    who.actor,
                    adder,
                ),
            )
            c.execute(
                'INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,?,?)',
                (gid, cid, subject, who.actor, now),
            )
            H.event(c, who.actor, 'credential.migrated', cid, {'env': item.env, 'bot': bot, 'grant': gid})
            api_tools.ensure_tool(c, who, cid, from_computer=True, value=value)  # already in use from the computer

        later = []
        for item in body.credentials:
            if not first and not item.env.startswith('HUB_'):
                continue  # the bot migrated before: only the HUB_ keys 0.2.30 could not take
            if item.env in RESERVED_ENV or item.env.startswith(RESERVED_PREFIXES):
                raise Problem('env', 'A Computer setting cannot be granted as a Credential', 422)
            # Even a revoked grant wins over an old file: migration never resurrects access.
            if c.execute(
                'SELECT 1 FROM credentials v JOIN credential_grants g ON g.credential_id=v.id '
                'WHERE v.env=? AND g.subject=?',
                (item.env, subject),
            ).fetchone():
                continue
            # A write key of an ads, payments or CRM vendor stays a key, policy first: never taken for a setting.
            if (
                item.kind != 'file'
                and not tool_services.protected(tool_services.match(env=item.env) or '')
                and tool_settings.is_setting(item.env, item.value.get_secret_value())
            ):
                later.append(item)  # after the keys: a setting goes on a tool one of them is a key of
                continue
            keep(item)
        for item in later:
            if not tool_settings.import_for_bot(c, who, bot, item.env, item.value.get_secret_value()):
                keep(item)
        if first:
            pending.remove(bot)
            c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (encode(pending), FILE_MIGRATION))
        if bot in hub_pending:
            hub_pending.remove(bot)
            c.execute('UPDATE registry_metadata SET value=? WHERE key=?', (encode(hub_pending), HUB_MIGRATION))
        return {'migrated': True}


def _acting(request: Request, body, message_id=None):
    """For "Add to credentials" / "Do this for me": the caller, or the person
    whose message to Agent Ops asked for this, checked with that person's own rights."""
    store, delegate = of(request).store, _services(request).delegate
    who = request.state.identity
    message_id = message_id or getattr(body, 'on_behalf_of', None)
    if not message_id:
        return who
    if delegate is None:
        raise Problem('forbidden', 'Delegated credential changes are not enabled', 403)
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        person = delegate(c, who, message_id)
        H.event(
            c,
            who.actor,
            'credential.change_delegated',
            request.url.path,
            {'on_behalf_of': person.actor, 'message_id': message_id},
        )
    return person


@router.get('/api/v2/credentials')
def inventory(request: Request, deps: Injected, on_behalf_of: str = ''):
    # Metadata only (names, bot key names, grants; never a secret), so Agent Ops can find the
    # credential a person asked it to grant (no manual steps).
    store = deps.store
    vault = _services(request).vault
    who = _acting(request, None, on_behalf_of) if on_behalf_of else request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        if who.role == 'bot' and not on_behalf_of and str(who.actor).startswith('bot:'):
            # A bot sees the names and env names of what it is granted or may remove, with no preview or grants.
            ids = granted(c, who.actor)
            mine = []
            for row in c.execute(
                "SELECT * FROM credentials WHERE kind NOT IN ('login','service') ORDER BY lower(name),id"
            ):
                remove = adder_may_remove(c, who, row, vault.admins, vault.auth)
                if remove or row['id'] in ids:
                    mine.append(
                        {k: v for k, v in vault.brief(row).items() if k != 'preview'}
                        | {'can_reveal': False, 'can_remove': remove, 'grants': []}
                        | ({'tool_id': row['tool_id']} if remove else {})
                    )
            return {
                'credentials': mine,
                'can_manage': False,
                'people': [],
                'bots': [],
                'computers': [],
                'configured': vault.configured,
                'key_storage': vault.cipher.storage,
            }
        if who.role not in ('human', 'owner'):
            raise Problem(
                'forbidden', ask_admin_detail(c, vault.admins, 'share credentials, or grant you access to one'), 403
            )
        admin = administrator(c, who, vault.admins)
        open_vault = can_open(c, who, vault.admins)
        rows, added, own = [], False, owned(c, who)
        from . import api_tools

        hidden = api_tools.hidden_keys(c, who, vault.admins, vault.auth)  # keys of tools this person may not see
        # A website account is listed on its website tool (backend/website_tools.py), never here.
        visible = [
            row
            for row in c.execute(
                "SELECT * FROM credentials WHERE kind NOT IN ('login','service') ORDER BY lower(name),id"
            )
            if row['id'] not in hidden
        ]
        # `permitted` for every row at once: the hidden keys are gone, so a grant or an administrator decides.
        held = explicitly_granted(c, who.actor)
        listed = [row['id'] for row in visible if admin or row['id'] in held or row['id'] in own]
        used, shared = last_used_each(c, listed), {cid: [] for cid in listed}
        for g in c.execute(
            'SELECT credential_id,id,subject,granted_by,created_at FROM credential_grants WHERE revoked_at IS NULL '
            'AND credential_id IN (SELECT value FROM json_each(?)) ORDER BY credential_id,subject',
            (json.dumps(listed),),
        ):
            shared[g['credential_id']].append({k: g[k] for k in ('id', 'subject', 'granted_by', 'created_at')})
        for row in visible:
            # A credential this person added is listed for sharing (its grants too), never revealed unless granted.
            mine = row['id'] in own
            revealable = open_vault and (admin or row['id'] in held)
            remove = admin or adder_may_remove(c, who, row, vault.admins, vault.auth)
            if not (revealable or mine):
                if remove:
                    rows.append(
                        {k: row[k] for k in ('id', 'name', 'kind', 'env', 'tool_id')}
                        | {
                            'stored': row['ciphertext'] is not None,
                            'added_by': row['created_by'],
                            'can_reveal': False,
                            'can_remove': True,
                            'remove_only': True,
                            'grants': [],
                        }
                    )
                continue
            added |= mine
            # tool_id: the API tool that holds it as a key, so Tools lists it on that tool, not as a loose key.
            item = (
                vault.brief(row)
                | {'can_reveal': revealable, 'can_remove': remove, 'tool_id': row['tool_id']}
                | used.get(row['id'], {'last_used_at': None, 'last_used_by': ''})
            )
            item['grants'] = [
                g
                | {
                    'can_revoke': admin
                    or TA.may_change_access(
                        c, who, TA.key(row['id'], g), action=TA.REVOKE, admins=vault.admins, auth=vault.auth
                    )
                }
                for g in shared[row['id']]
                if admin or mine or g['subject'] == who.actor or g['granted_by'] == who.actor
            ]
            rows.append(item)
        if not rows and not open_vault:
            raise Problem(
                'forbidden', ask_admin_detail(c, vault.admins, 'share credentials, or grant you access to one'), 403
            )
        people = [dict(r) for r in c.execute('SELECT id,name,email FROM humans ORDER BY name')] if admin else []
        bots = [
            dict(r)
            for r in c.execute(
                'SELECT b.id AS id,b.slug AS slug,b.display_name AS name,bc.owner_id FROM bots b JOIN bot_config bc ON bc.bot=b.id ORDER BY b.display_name'
            )
            if admin
            or r['owner_id'] == H.actor_id(who.actor)
            or (added and TA.manages(c, who, 'bot:' + r['id'], vault.auth))
        ]
        # The computers a model key is shared with by name (Settings > Computers, "Shared with"), named on its grants.
        computers = (
            [dict(r) for r in c.execute("SELECT id,label FROM runners ORDER BY lower(label),id")] if admin else []
        )
        return {
            'credentials': rows,
            'can_manage': admin,
            'people': people,
            'bots': bots,
            'computers': computers,
            'configured': vault.configured,
            'key_storage': vault.cipher.storage,
        }


@router.post('/api/v2/credentials')
def create(request: Request, body: CredentialWrite):
    vault = _services(request).vault
    who = _acting(request, body)
    return vault.change(
        who,
        request.url.path,
        request.headers.get('idempotency-key'),
        body,
        lambda c, w: TA.require(c, w, TA.key(), action=TA.CREATE, admins=vault.admins, auth=vault.auth),
        lambda c: vault.write(c, who, body),
    )


@router.post('/api/v2/credentials/{cid}')
def update(request: Request, cid: str, body: CredentialWrite):
    # On a person's behalf only the name and bot key name may change: never the secret.
    vault = _services(request).vault
    if body.on_behalf_of and body.secret is not None:
        raise Problem('forbidden', 'A stored secret is changed only by a credential administrator', 403)
    who = _acting(request, body)
    return vault.change(
        who,
        request.url.path,
        request.headers.get('idempotency-key'),
        body,
        lambda c, w: TA.require(c, w, TA.key(), action=TA.EDIT, admins=vault.admins, auth=vault.auth),
        lambda c: vault.write(c, who, body, cid),
    )


@router.post('/api/v2/credentials/{cid}/grants')
def grant(request: Request, cid: str, body: CredentialGrant, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    propose = _services(request).propose
    who = _acting(request, body)
    from .tools_delegation import DELEGATE_VIAS

    if body.subject == COMPUTERS:
        raise Problem('subject', MODELS_FOR_COMPUTERS, 422)
    if who.via in DELEGATE_VIAS and not who.confirmed and propose:
        # Agent Ops giving a bot a stored credential for a credential administrator who asked in chat runs at once, as
        # them: their own rights allow it, and a bot only ever gets what is explicitly granted to it. Anyone else is
        # refused here in plain words (backend/tool_access.py); a click stays for a person's access, every computer's,
        # and a holder passing on what they were granted.
        with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
            validate_identity(c, who)
            TA.require(c, who, TA.key(cid), body.subject, TA.GRANT, admins=vault.admins, auth=vault.auth)
            if not body.subject.startswith('bot:') and body.subject != who.actor:
                name = vault.row(c, cid)['name']
                if who.via != 'botops':
                    # The Tools Owner gives bots, and the person who asked, keys; anyone else's access is their tap.
                    raise Problem(
                        'forbidden',
                        f"Giving {body.subject} the stored credential {name} is the person's own tap in Tools: "
                        'open the key and add them under Who can use it',
                        403,
                        extra={'fix': 'Add them under Who can use it', 'link': '#/tools/keys?show=credentials'},
                    )
                return propose(
                    c,
                    who,
                    'POST',
                    request.url.path,
                    {'subject': body.subject},
                    f"Give {body.subject} the stored credential {name}",
                )
    return vault.change(
        who,
        request.url.path,
        request.headers.get('idempotency-key'),
        body,
        lambda c, w: TA.require(c, w, TA.key(cid), body.subject, TA.GRANT, admins=vault.admins, auth=vault.auth),
        lambda c: vault.grant(c, who, cid, body.subject),
    )


@router.post('/api/v2/credentials/{cid}/grants/{gid}/revoke')
def revoke(request: Request, cid: str, gid: str, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        require_seen(c, who, cid, vault.admins)
        row = c.execute(
            'SELECT subject,granted_by FROM credential_grants WHERE id=? AND credential_id=?', (gid, cid)
        ).fetchone()
        if not row:
            TA.require(c, who, TA.key(), action=TA.REVOKE, admins=vault.admins, auth=vault.auth)
            raise Problem('not_found', 'Grant not found', 404)
        TA.require(c, who, TA.key(cid, row), action=TA.REVOKE, admins=vault.admins, auth=vault.auth)
        c.execute(
            'UPDATE credential_grants SET revoked_at=coalesce(revoked_at,?),revoked_by=? WHERE id=?',
            (H.now(), who.actor, gid),
        )
        from .agent_subscriptions import revoke_parent

        revoke_parent(c, who.actor, gid)
        H.event(c, who.actor, 'credential.revoked', cid, {'grant': gid, 'subject': row['subject']})
        if vault.row(c, cid)['kind'] == LOGIN:
            from .website_tools import _close

            _close(cid)
        return {'ok': True}


@router.delete('/api/v2/credentials/{cid}')
def delete(request: Request, cid: str, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        from . import api_tools

        if not TA.admin(c, who, vault.admins):
            candidate = c.execute('SELECT * FROM credentials WHERE id=? AND kind!=?', (cid, SERVICE)).fetchone()
            if candidate is None or not adder_may_remove(c, who, candidate, vault.admins, vault.auth):
                TA.require(c, who, TA.key(), action=TA.DELETE, admins=vault.admins, auth=vault.auth)
            elif candidate['kind'] == LOGIN:
                from .website_tools import delete_account

                return delete_account(c, who, candidate['tool_id'], cid, vault.admins, vault.auth)
        elif api_tools.key_hidden(c, who, cid, vault.admins, vault.auth):
            raise Problem('not_found', 'Credential not found', 404)
        TA.person_only(c, who, TA.key(cid))  # Rule P, on the key itself
        api_tools.refuse_finance_key(c, [cid])  # a Finance source still reads it (409 key_in_use)
        row = vault.row(c, cid)
        from .model_subscriptions import before_delete

        before_delete(c, who, cid)
        grants = c.execute('DELETE FROM credential_grants WHERE credential_id=?', (cid,)).rowcount
        c.execute('DELETE FROM credentials WHERE id=?', (cid,))
        api_tools.key_gone(c, who, row, grants)  # credential.deleted keeps its last name, and its tool's event
        if row['kind'] == LOGIN:
            from .website_tools import _close

            _close(cid)
        return {'deleted': True, 'id': cid}


@router.post('/api/v2/credentials/{cid}/reveal')
def reveal(request: Request, cid: str, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        return vault.reveal(c, request.state.identity, cid)


@router.get('/api/v2/credential-runtime')
async def runtime(
    request: Request,
    deps: Injected,
    subscription_runtime: Literal["claude", "codex"] | None = None,
):
    return await anyio.to_thread.run_sync(
        _runtime, request, deps, subscription_runtime, limiter=request.app.state.grant_threads
    )


def _runtime(request: Request, deps: Injected, subscription_runtime: Literal["claude", "codex"] | None):
    store = deps.store
    vault = _services(request).vault
    from . import relationship_runs, tool_proxy
    from .providers import MODEL_KEY_NAMES

    who = request.state.identity
    if who.role != 'bot':
        raise Problem('forbidden', 'An active bot run is required', 403)
    relationship = who.actor == relationship_runs.ACTOR
    cipher = _OpenOnce(vault.cipher)
    # Read-first fast path: skip the write lock on turn start when no payer return or credential delivery will write.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        validate_identity(c, who)
        payer_wait = bool(
            who.attempt_id
            and c.execute(
                "SELECT 1 FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id "
                "WHERE s.attempt_id=? AND s.runtime=a.handed_runtime AND s.delivery IN ('','agent','legacy') "
                "AND (? IS NULL OR s.runtime=?)",
                (who.attempt_id, subscription_runtime, subscription_runtime),
            ).fetchone()
        )
        if not payer_wait:
            explicit = explicitly_granted(c, who.actor)
            held = explicit if relationship else granted(c, who.actor)
            needs_write = False
            if held:
                proxied = {} if relationship else tool_proxy.proxied_tools(c)
                for row in c.execute(RUN_ROWS):
                    if row['ciphertext'] is None or row['id'] not in held:
                        continue
                    if (
                        not relationship
                        and model_env(row['name'], row['kind'], row['env']) in MODEL_KEY_NAMES
                        and row['tool_id'] is None
                    ):
                        continue
                    if relationship and not relationship_model_key(row):
                        continue
                    _, way = held_at_read(c, proxied, row, who.actor, cipher)
                    if way != 'skip':
                        needs_write = True
                        break
            if not needs_write:
                if relationship:
                    return {'credentials': []}
                from . import tool_settings

                values = tool_settings.runtime_items(c, held, set()) if held else []
                return {
                    'credentials': values,
                    **({'subscription_activated': False} if subscription_runtime else {}),
                }
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        validate_identity(c, who)
        from . import model_subscriptions

        # A turn's payer reaches it only as its own attempt credential: an older or retired delivery waits for a new
        # claim rather than running on the bot's ordinary grants.
        if (
            who.attempt_id
            and c.execute(
                "SELECT 1 FROM attempt_subscriptions s JOIN attempts a ON a.id=s.attempt_id "
                "WHERE s.attempt_id=? AND s.runtime=a.handed_runtime AND s.delivery IN ('','agent','legacy') "
                "AND (? IS NULL OR s.runtime=?)",
                (who.attempt_id, subscription_runtime, subscription_runtime),
            ).fetchone()
        ):
            request.app.state.execution.return_payer_claim(c, who.runner_id, who.attempt_id)
            return JSONResponse(
                {"error": "payer_wait", "detail": model_subscriptions.PAYER_UNAVAILABLE}, status_code=409
            )
        values = []
        explicit = explicitly_granted(c, who.actor)
        held = explicit if relationship else granted(c, who.actor)
        # A proxied tool's key stays here: the run gets a token for the proxy instead (backend/tool_proxy.py).
        proxied = {} if relationship else tool_proxy.proxied_tools(c)
        # A website account never reaches a run: its browser commands type it (backend/website_tools.py).
        rows = [
            row
            for row in c.execute(RUN_ROWS)
            if row['ciphertext'] is not None
            and row['id'] in held
            and (
                relationship_model_key(row)
                if relationship
                # Computer runtime providers reach a turn only through Paid by.
                else row['tool_id'] is not None
                or model_env(row['name'], row['kind'], row['env']) not in MODEL_KEY_NAMES
            )
        ]
        tools = _tools_of(c, rows, proxied)
        uses = []  # recorded after every read: a write empties the snapshot's cache (backend/read_cache.py)
        for row in rows:
            tool, way = held_at_read(c, proxied, row, who.actor, cipher, tools=tools)
            if way == 'skip':
                continue
            if tool is not None:
                values.append(
                    tool_proxy.runtime_item(
                        c,
                        vault,
                        store.settings,
                        row,
                        tool,
                        who.actor,
                        attempt=who.attempt_id,
                        agent=bool(who.agent),
                    )
                )
                uses.append(('credential.proxied', row['id'], {'attempt': who.attempt_id or None, 'tool': tool['id']}))
                continue
            detail = {'attempt': who.attempt_id or None}
            if row['id'] not in explicit:
                # A key the bot reads by default (backend/default_read.py) is a Read key: its value goes to
                # the run as a granted one's does, and never to a reveal.
                detail['default_read'] = True
            elif row['kind'] == OAUTH:
                raise Problem('forbidden', 'A sign-in is never shown: its tokens stay with Tico', 403)
            values.append({k: row[k] for k in ('id', 'name', 'env', 'kind')} | {'value': cipher.decrypt(c, row)})
            uses.append(('credential.revealed', row['id'], detail))
        reply: dict[str, Any] = {'credentials': values}
        if not relationship:
            # Never the Tico AI Gateway's key: a run reaches it through its runner (runner-gateway-credentials below).
            # Each held key of an MCP tool brings its server, with no bot.yaml entry (backend/mcp_connect.py).
            from .mcp_connect import runtime_servers

            mcp = {row['id'] for row in rows if row['tool_id'] in tools and tools[row['tool_id']]['mcp_url']}
            servers = runtime_servers(c, [v for v in values if v['id'] in mcp])
            # The settings of each tool it holds a key of (backend/tool_settings.py): plain values, after the keys.
            from . import tool_settings

            values += tool_settings.runtime_items(c, held, {v['env'] for v in values if v.get('env')})
            reply |= {
                **({'mcp_servers': servers} if servers else {}),
                **({'subscription_activated': False} if subscription_runtime else {}),
            }
        for action, cid, detail in uses:
            record_use(c, who.actor, action, cid, detail, windowed=bool(who.attempt_id))
        return reply


@router.get('/api/v2/runner-gateway-credentials')
def gateway_credentials(request: Request, attempt: str, deps: Injected):
    """The Tico AI Gateway's key and URL for a run on a Tico model, to the computer running it and to nothing else.
    The run itself never holds the key; its runner relays its calls (runner-rs/src/gateway_relay.rs)."""
    store = deps.store
    vault = _services(request).vault
    who = request.state.identity
    if who.role != 'runner':
        raise Problem('forbidden', 'Only a registered computer may ask for this', 403)
    from .gateway_connection import handed, has_run_key, run_credentials_for, wanted

    # Read-first fast path: turns not handed a Tico model (or with no gateway key configured) need no write lock.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        if not c.execute('SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL', (who.runner_id,)).fetchone():
            raise Problem('forbidden', 'Only a registered computer may ask for this', 403)
        row = c.execute('SELECT runner_id,state FROM attempts WHERE id=?', (attempt,)).fetchone()
        if not row or row['runner_id'] != who.runner_id:
            raise Problem('forbidden', 'That run is not on this Computer', 403)
        if row['state'] not in ('leased', 'running'):
            raise Problem('stale_lease', 'That run has ended', 409)
        if not wanted(handed(c, attempt)) or not has_run_key(c, store.settings):
            return {'credentials': []}
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        if not c.execute('SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL', (who.runner_id,)).fetchone():
            raise Problem('forbidden', 'Only a registered computer may ask for this', 403)
        row = c.execute('SELECT runner_id,state FROM attempts WHERE id=?', (attempt,)).fetchone()
        if not row or row['runner_id'] != who.runner_id:
            raise Problem('forbidden', 'That run is not on this Computer', 403)
        if row['state'] not in ('leased', 'running'):
            raise Problem('stale_lease', 'That run has ended', 409)
        return {'credentials': run_credentials_for(c, vault, store.settings, who, attempt)}


@router.get('/api/v2/runner-watcher-credentials')
def watcher_credentials(request: Request, bot: str, deps: Injected):
    store = deps.store
    vault = _services(request).vault
    who = request.state.identity

    def placed(c):
        _migration_runner(c, who)
        if not c.execute(
            'SELECT 1 FROM assignments a JOIN bots b ON b.id=a.bot '
            'WHERE a.runner_id=? AND a.bot=? AND b.state=\'active\'',
            (who.runner_id, bot),
        ).fetchone():
            raise Problem('forbidden', 'That active bot is not on this Computer', 403)

    # Most watchers hold no credential: answer those from a read, so the poll never queues for the write lock.
    # Sending a value records it, so that and its checks run in one write transaction, as before.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        bot = (H.resolve_bot(c, bot) or {}).get('id', bot)
        placed(c)
        held = granted(c, 'bot:' + bot)
        if not any(
            row['id'] in held
            for row in c.execute(
                "SELECT id FROM credentials WHERE ciphertext IS NOT NULL AND env!='' AND kind!='login'"
            )
        ):
            from . import tool_settings

            return {'credentials': tool_settings.runtime_items(c, held)}
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        placed(c)
        values = []
        held = granted(c, 'bot:' + bot)
        from . import tool_proxy

        proxied = tool_proxy.proxied_tools(c)
        rows = [
            row for row in c.execute(RUN_ROWS) if row['ciphertext'] is not None and row['env'] and row['id'] in held
        ]
        tools = _tools_of(c, rows, proxied)
        cipher = _OpenOnce(vault.cipher)
        uses = []  # recorded after every read: a write empties the snapshot's cache (backend/read_cache.py)
        for row in rows:
            tool, way = held_at_read(c, proxied, row, 'bot:' + bot, cipher, tools=tools)
            if way == 'skip':
                continue
            detail = {'bot': bot, 'runner': who.runner_id, 'use': 'watcher'}
            if tool is not None:
                values.append(
                    tool_proxy.runtime_item(c, vault, store.settings, row, tool, 'bot:' + bot, runner=who.runner_id)
                )
                uses.append(('credential.proxied', row['id'], detail | {'tool': tool['id']}))
                continue
            values.append({'id': row['id'], 'env': row['env'], 'kind': row['kind'], 'value': cipher.decrypt(c, row)})
            uses.append(('credential.sent_to_computer', row['id'], detail))
        from . import tool_settings

        values += tool_settings.runtime_items(c, held, {v['env'] for v in values})
        for action, cid, detail in uses:
            record_use(c, who.actor, action, cid, detail, windowed=True)
        return {'credentials': values}


@router.get('/api/v2/runner-model-credentials')
def model_credentials(request: Request, runtime: str, deps: Injected, login: str = ''):
    """The model key or token this computer signs `runtime` in with: the key subscription it is given that is kept
    in the vault (its own, added from Settings > Computers before D11-4, or a shared one). Only those, named for
    this runtime: never one granted to a bot, never a subscription sealed in Settings > Providers. Runners of
    v0.6.0-rc.1 on poll it, so the reply keeps its shape, and `login` (a key job's id) is still taken and answered
    with nothing (backend/model_subscriptions.py keys_for)."""
    store = deps.store
    vault = _services(request).vault
    who = request.state.identity
    names = providers.MODEL_KEYS.get(runtime)
    if who.role != 'runner':
        raise Problem('forbidden', 'Only a registered computer may ask for this', 403)
    # A retired runtime (Cursor) hands out no key, but an older runner still polls it: it reads `clear_key` from the
    # same reply, so a key removed since is dropped from its cache instead of the poll failing first.
    if not names and runtime not in RETIRED_RUNTIMES:
        raise Problem('runtime', 'That runtime has no key or token to sign in with', 422)
    from .model_subscriptions import keys_for

    def chosen(c):
        if not c.execute('SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL', (who.runner_id,)).fetchone():
            raise Problem('forbidden', 'Only a registered computer may ask for this', 403)
        # The key it is given; none once a person cleared it or signed it out (model_login).
        return keys_for(c, vault, who.runner_id, runtime, login)

    # Most computers poll with no key to send (signed out, or on a subscription): answer those from a read,
    # so the poll never queues for the write lock. Sending a key records it, so that runs in one write transaction.
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        reply, sent = chosen(c)
    if not sent:
        return reply
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        reply, sent = chosen(c)
        for cid in sent:
            record_use(
                c,
                who.actor,
                'credential.sent_to_computer',
                cid,
                {'runtime': runtime, 'runner': who.runner_id},
                windowed=False,
            )
        return reply
