"""Named Pools of computers, managed by owners and admins."""

from typing import Literal
from fastapi import Query, Request
from pydantic import Field

from . import api_routing, cloud_machines as CM, cloud_machines_pressure, compute_pool, hubdb_pools as pools
from .api_contract import api_v2
from .api_answers.pools import PoolSummary, PoolList, PoolDetail, PoolMembership, PoolDeleted
from .store import encode
from .deps import Injected
from .models import Contract, Empty
from .store import Problem

router = api_routing.router()


class PoolCreate(Contract):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    slug: str | None = Field(None, max_length=100, pattern="^[a-z0-9]+(-[a-z0-9]+)*$")


class PoolChange(Contract):
    name: str | None = Field(None, min_length=1, max_length=100, pattern=r"\S")
    tico_machines_mode: Literal["off", "auto", "fixed"] | None = None
    tico_machines_count: int | None = Field(None, ge=0, le=8)
    tico_machines_min: int | None = Field(None, ge=0, le=8)
    tico_machines_size: str | None = Field(None, min_length=1, max_length=20)
    always_on: bool | None = None
    pause_minutes: int | None = Field(None, ge=5, le=1440)
    grow_storage: bool | None = None
    burst_enabled: bool | None = None
    guidance: str | None = Field(None, max_length=1000)


class PoolMember(Contract):
    runner_id: str = Field(min_length=1, max_length=200)


def write(request, deps, body, run):
    if not deps.auth.bot_admin(request.state.identity):
        raise Problem("forbidden", "Only owners and admins can change Pools", 403)
    return deps.mutate(request, body, run)


@router.get("/api/v2/pools", **api_v2("Computers", "listPools", "List Pools with computer and bot counts", PoolList))
def list_pools(request: Request, deps: Injected, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=50)):
    deps.auth.domain(request.state.identity)
    with deps.store.read() as c:
        rows = c.execute(pools.SUMMARY + " ORDER BY p.slug LIMIT ? OFFSET ?", (limit + 1, offset)).fetchall()
        page = []
        budget = 64 * 1024
        for row in rows[:limit]:
            item = pools.summary(row)
            budget -= len(encode(item).encode()) + 1
            if page and budget < 0:
                break
            page.append(item)
        return {"pools": page, "next_offset": offset + len(page) if len(rows) > len(page) else None}


@router.post("/api/v2/pools", **api_v2("Computers", "createPool", "Create a Pool", PoolSummary))
def create_pool(request: Request, body: PoolCreate, deps: Injected):
    def run(c):
        pool = pools.create(c, body.name.strip(), body.slug, deps.settings)
        if pool["is_default"] and CM.row(c, CM.SHARED):
            pools.sync_default(c)
            return pools.find(c, "default")
        return pool

    return write(request, deps, body, run)


@router.get(
    "/api/v2/pools/{pool}", **api_v2("Computers", "showPool", "Show a Pool, its computers and visible bots", PoolDetail)
)
def show_pool(request: Request, pool: str, deps: Injected):
    who = request.state.identity
    deps.auth.domain(who)
    with deps.store.read_transaction() as c:
        found = pools.find(c, pool)
        access = deps.auth.bot_accesses(c, who)
        bots = c.execute(
            "SELECT b.id,b.slug FROM bot_pools p JOIN bots b ON b.id=p.bot WHERE p.pool_id=? ORDER BY b.slug",
            (found["id"],),
        )
        return {
            **found,
            "members": pools.members(c, found["id"]),
            "bots": [b["slug"] for b in bots if (access.get(b["id"]) or {}).get("see")],
            "week": cloud_machines_pressure.week(c, found["id"]),
        }


@router.patch("/api/v2/pools/{pool}", **api_v2("Computers", "updatePool", "Change Pool settings", PoolSummary))
def update_pool(request: Request, pool: str, body: PoolChange, deps: Injected):
    def run(c):
        found = pools.find(c, pool)
        fields = body.model_dump(exclude_none=True)
        if body.tico_machines_size and body.tico_machines_size not in CM.size_names(c):
            raise Problem("validation", "Unknown Tico machine size", 422)
        if body.name:
            fields["name"] = body.name.strip()
        if body.guidance is not None:
            fields["guidance"] = body.guidance.strip()
        pools.update(c, found["id"], fields)
        if found["is_default"] and fields.keys() - {"name", "burst_enabled", "guidance"}:
            mode = body.tico_machines_mode or found["tico_machines_mode"]
            if body.tico_machines_count is not None and body.tico_machines_mode is None:
                mode = "fixed"
            CM.change_shared(
                c,
                deps.auth,
                request.state.identity,
                body.tico_machines_size,
                body.always_on,
                body.pause_minutes,
                body.grow_storage,
                0 if mode == "off" else body.tico_machines_count,
                "fixed" if mode == "off" else mode,
                body.tico_machines_min,
            )
            pools.sync_default(c, mode)
        elif fields.keys() & {"tico_machines_size", "always_on", "pause_minutes", "grow_storage"}:
            CM.apply_pool_machine_settings(
                c,
                request.state.identity.actor,
                CM.base_slots(c, found["id"]),
                body.tico_machines_size,
                body.always_on,
                body.pause_minutes,
                body.grow_storage,
            )
        if body.burst_enabled is not None:
            compute_pool.follow_pool(c, deps, request.state.identity, body.burst_enabled)
        return pools.find(c, pool)

    return write(request, deps, body, run)


@router.delete(
    "/api/v2/pools/{pool}", **api_v2("Computers", "deletePool", "Delete an empty, non-default Pool", PoolDeleted)
)
def delete_pool(request: Request, pool: str, deps: Injected):
    def run(c):
        found = pools.find(c, pool)
        if found["is_default"] or found["bot_count"] or found["byo_count"] or found["tico_count"]:
            raise Problem("conflict", "Only an empty, non-default Pool can be deleted", 409)
        c.execute("DELETE FROM compute_pools WHERE id=?", (found["id"],))
        if found["burst_enabled"]:
            compute_pool.follow_pool(c, deps, request.state.identity, False)
        return {"deleted": True}

    return write(request, deps, Empty(), run)


@router.post(
    "/api/v2/pools/{pool}/members", **api_v2("Computers", "addPoolMember", "Add a computer to a Pool", PoolMembership)
)
def add_member(request: Request, pool: str, body: PoolMember, deps: Injected):
    def run(c):
        found, rid = pools.find(c, pool), pools.computer(c, body.runner_id)
        rented = c.execute("SELECT 1 FROM cloud_machines WHERE runner_id=?", (rid,)).fetchone()
        if rented and found["tico_machines_mode"] == "off":
            # The next look would empty and delete it.
            raise Problem("conflict", "This Pool rents no Tico machines. Set its machines to auto or fixed first", 409)
        return pools.add(c, found["id"], rid, request.state.identity.actor)

    return write(request, deps, body, run)


@router.delete(
    "/api/v2/pools/{pool}/members/{runner_id}",
    **api_v2("Computers", "removePoolMember", "Drain or remove a computer from a Pool", PoolMembership),
)
def remove_member(request: Request, pool: str, runner_id: str, deps: Injected):
    return write(
        request,
        deps,
        Empty(),
        lambda c: pools.remove(c, pools.find(c, pool)["id"], pools.computer(c, runner_id, removing=True)),
    )
