"""The model one task's runs use: `tico task create --model`, `tico task model`, `POST /api/v2/tasks/{id}/model`, and a
routine's bot_turn step, which stamps its choice on the task its run opens. It is kept per task in `task_run_models`,
apart from the check model (backend/check_models.py), which holds when it cannot run: this falls back, to the bot's
task model and then the bot's own model (backend/task_models.py `pick`). Whoever may set the bot's model may set this,
and a bot never does, not even on its own task."""

from . import hubdb as H
from . import providers
from . import shared_bots
from .harnesses import runtime_of


ONE_SQL = (
    "SELECT harness,runtime,model,effort AS reasoning_effort,compact_at,set_by,set_at FROM task_run_models "
    "WHERE task_id=?"
)


def prime(c, task_ids):
    """Seed `of`'s read for these tasks, one query for all: few tasks have a choice of their own."""
    from .read_cache import cache, prime as seed, projected

    if cache(c) is None or not H._has_table(c, "task_run_models"):
        return
    cols = ("harness", "runtime", "model", "reasoning_effort", "compact_at", "set_by", "set_at")
    for part in H.chunks(sorted({tid for tid in task_ids if tid})):
        sql = ONE_SQL.replace("SELECT ", "SELECT task_id,").replace("=?", f" IN ({','.join('?' * len(part))})")
        found = {row["task_id"]: projected(row, cols) for row in c.execute(sql, part)}
        seed(c, ONE_SQL, {(tid,): found.get(tid) for tid in part})


def of(c, task_id):
    """The task's own choice {harness, runtime, model, reasoning_effort, compact_at, set_by, set_at}, or None when its
    runs use the bot's task model. An empty `model` is a window alone (`compact_at`): its runs keep the bot's model."""
    if not task_id or not H._has_table(c, "task_run_models"):
        return None
    row = H._one(c, ONE_SQL, (task_id,))
    if not row:
        return row
    # A task saved on a retired id (`mercury-3`) runs on the id it is now (gateway_tiers.new_id), at its saved effort
    # only when that model takes it. On the id it was saved on, the effort checked at save runs as saved.
    model = providers.gateway_tiers.new_id(row["model"])
    effort = row["reasoning_effort"]
    if model != row["model"] and effort not in tuple((providers.MODEL_BY_ID.get(model) or {}).get("efforts") or ()):
        effort = ""
    return {**row, "model": model, "reasoning_effort": effort}


def window(compact_at):
    """A choice that sets only where the task's runs compact: they keep the bot's model."""
    return {"harness": "", "runtime": "", "model": "", "reasoning_effort": "", "compact_at": compact_at}


def stamped(model, effort="", harness="", compact_at=None, models=None):
    """A routine step's choice as the save kept it, not checked again: a model retired since is not run on, and the turn
    falls back saying why (task_models.why_not). Its effort is the one named, else the model's default, as
    task_models.choice_of gives it; its harness is the one named, else the model's first. With no model it is only
    its window (`compact_at`)."""
    if not model:
        return window(compact_at)
    # `models`: providers.accepted, so a model only a harness reports has its harness and runtime.
    row = (providers.MODEL_BY_ID if models is None else models).get(model) or {}
    harness = str(harness or "").strip().lower() or str(next(iter(row.get("harnesses") or ()), "") or "")
    effort = str(effort or "").strip().lower() or str(row.get("default_effort") or "")
    return {
        "harness": harness,
        "runtime": runtime_of(harness) or str(row.get("runtime") or ""),
        "model": row.get("id") or model,  # a retired id (`mercury-3`) stamps the id it is now
        "reasoning_effort": effort,
        "compact_at": compact_at,
    }


def _label(choice):
    if not choice:
        return ""
    effort = choice.get("reasoning_effort") or ""
    size = choice.get("compact_at")
    window_said = (f"{size // 1_000_000}M" if size % 1_000_000 == 0 else f"{size // 1000}k") if size else ""
    words = [f"{choice.get('model') or ''}{f' ({effort})' if effort else ''}", f"compact {window_said}" if size else ""]
    return ", ".join(w for w in words if w)


def set_choice(c, actor, task_id, choice, note=""):
    """Keep `choice` on the task (checked by task_models.choice_of, or stamped), or clear it with None. The task's
    history says what it was and what it is now. Returns what the task has now."""
    before = of(c, task_id)
    if choice is None:
        c.execute("DELETE FROM task_run_models WHERE task_id=?", (task_id,))
    else:
        c.execute(
            "INSERT INTO task_run_models(task_id,runtime,model,harness,effort,compact_at,set_by,set_at) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET runtime=excluded.runtime,model=excluded.model,"
            "harness=excluded.harness,effort=excluded.effort,compact_at=excluded.compact_at,"
            "set_by=excluded.set_by,set_at=excluded.set_at",
            (
                task_id,
                choice["runtime"],
                choice["model"],
                choice["harness"],
                choice["reasoning_effort"],
                choice.get("compact_at") or None,
                actor,
                H.now(),
            ),
        )
    H._task_event(c, task_id, actor, "run_model", _label(before), _label(choice), note)
    return of(c, task_id)


def moved(c, actor, task_id):
    """A task handed to another owner loses its own model: whoever chose it chose it for the bot that had the task, and
    nobody has chosen one for the new owner's bot. The task's history says so."""
    if of(c, task_id):
        set_choice(c, actor, task_id, None, note="Cleared when the task changed owner")


def may_set(c, auth, who, bot):
    """Whether `who` may set the model `bot`'s tasks run on: whoever may manage the bot whose model that is
    (Auth.bot_manager, the rule settings_admin applies to the bot's own model; a branch's is its original's), never a
    bot, whatever it manages."""
    return who.role != "bot" and bool(auth.bot_manager(c, who, shared_bots.model_bot(c, bot)))
