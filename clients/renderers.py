"""Human-readable text renderers for Growth, Brand, and Contacts CLI commands."""

import json


def _plain(value, indent=""):
    """Any JSON value as indented `key: value` lines, empty fields left out."""
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if v in (None, "", [], {}):
                continue
            if isinstance(v, (dict, list)):
                lines += [f"{indent}{k}:", *_plain(v, indent + "  ")]
            else:
                lines.append(f"{indent}{k}: {v}")
        return lines
    if isinstance(value, list):
        lines = []
        for v in value:
            if isinstance(v, (dict, list)):
                inner = _plain(v, indent + "  ")
                lines += [indent + "- " + inner[0].lstrip(), *inner[1:]] if inner else []
            else:
                lines.append(f"{indent}- {v}")
        return lines
    return [f"{indent}{value}"]


def _table(rows, cols):
    """Rows as aligned columns: cols are (header, key or function)."""
    cells = [[h for h, _ in cols]] + [
        ["" if (v := (f(r) if callable(f) else r.get(f))) is None else str(v) for _, f in cols] for r in rows
    ]
    widths = [max(len(row[i]) for row in cells) for i in range(len(cols))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in cells)


def _source_health(row):
    """A synced source's health in a few words: fresh, stale since, failing with the reason, waiting; - when typed."""
    state = row.get("health")
    if not state or state == "not_synced":
        return "-"
    if state == "failing":
        return f"failing: {row.get('last_error') or ''}".rstrip(": ")
    if state == "stale":
        return f"stale since {(row.get('health_since') or '')[:16]}".rstrip()
    return state


def _source_run(result):
    """One run's result: what it wrote and held, the rows it did not write, or why it failed. A database query source's
    `sync` only starts its bot's run, and says so."""
    if result.get("started"):
        return str(result.get("text") or "Started.")
    if not result.get("ok"):
        return f"Failing: {result.get('error')}. Nothing changed; 0 numbers written."
    lines = [f"Synced: {result.get('written', 0)} numbers written, {result.get('held', 0)} held beside a typed number."]
    for row in result.get("not_written") or []:
        lines.append(
            f"  not written: row {row.get('row')} {row.get('channel') or 'Unknown'} {row.get('month')}: "
            f"{row.get('reason')}"
        )
    more = (result.get("not_written_count") or 0) - len(result.get("not_written") or [])
    if more > 0:
        lines.append(f"  and {more} more rows not written")
    return "\n".join(lines)


GROWTH_STEPS = {"settings": "Settings", "channel": "First channel", "source": "Its source", "month": "First month"}


def growth_next(setup):
    """The next Growth setup step under a command's output (backend/modules/growth/growth_setup.py): what it is and its command, or
    who may do it when the caller may not. Nothing once setup is done."""
    nxt = (setup or {}).get("next") if not (setup or {}).get("done", True) else None
    if not nxt:
        return ""
    lines = [f"Next (step {nxt.get('number')} of {len(GROWTH_STEPS)}): {nxt.get('says')}"]
    if nxt.get("you_may"):
        lines.append("  " + str(nxt.get("command")))
        if nxt.get("then"):
            lines.append("  then: " + str(nxt["then"]))
    else:
        names = ", ".join(str(p.get("name")) for p in nxt.get("who_may") or [])
        who = "the owner, an admin or a bot" if nxt.get("bots_may") else "the owner or an admin"
        lines.append(f"  Only {who} can" + (f": {names}." if names else "."))
        propose = nxt.get("you_may_propose")
        if propose:  # a bot may propose it instead (backend/modules/growth/growth_proposals.py)
            oks = ", ".join(str(p.get("name")) for p in propose.get("oks") or [])
            lines.append("  You may propose it: " + str(propose.get("says")))
            lines.append("  " + str(propose.get("command")))
            lines.append(f"  tool: {propose.get('tool')}" + (f"; OK'd by {oks}" if oks else ""))
    return "\n".join(lines)


def _growth_setup_text(result):
    """`tico growth setup`: each step done or not, with when it was first done, then the next step and the dates."""
    steps = result.get("steps") or []
    done = sum(1 for s in steps if s.get("done"))
    nxt = (result.get("next") or {}).get("step")
    lines = ["Set up: done." if result.get("done") else f"Set up: {done} of {len(steps)} steps done."]
    for i, s in enumerate(steps, 1):
        mark = "done" if s.get("done") else "next" if s.get("step") == nxt else ""
        when = f"  {str(s['at'])[:10]}" if s.get("at") else ""
        lines.append(f"  {mark:<4}  {i}. {GROWTH_STEPS.get(s.get('step'), s.get('step'))}{when}")
    for key, label in (("first_opened_at", "First opened"), ("numbers_seen_at", "Numbers first seen")):
        if result.get(key):
            lines.append(f"{label}: {str(result[key])[:10]}")
    after = growth_next(result)
    return "\n".join(lines) + ("\n" + after if after else "")


def growth_text(fn, result):
    """`tico brand|growth ...` for a person: the summary as text, lists as tables, the rest as indented lines, and
    under a Growth read the next setup step while Growth is not set up. `--json` prints the API response instead."""
    if not isinstance(result, dict) or not fn.startswith("growth "):
        return _growth_body(fn, result)
    if fn == "growth setup":
        return _growth_setup_text(result)
    body = _growth_body(fn, {k: v for k, v in result.items() if k not in ("setup", "you_may")})
    after = growth_next(result.get("setup"))
    return body + ("\n" + after if after else "")


def _growth_body(fn, result):
    if not isinstance(result, dict):
        return "\n".join(_plain(result))
    if fn == "brand summary":
        return result.get("text") or "Nothing published yet."
    if fn == "brand check":
        hits = result.get("hits") or []
        if not hits:
            return f"No hits against brand v{result.get('n', 0)}." if result.get("n") else "No brand published yet."
        return "\n".join(
            f"{h['level']}: {h['kind']} \"{h['match']}\" at {h['index']}" + (f" ({h['rule']})" if h.get("rule") else "")
            for h in hits
        )
    if fn == "growth channel list" and not result.get("channels"):
        return "No channels yet."
    if fn == "growth source list" and not result.get("sources"):
        return "No sources yet."
    if fn == "growth cohort list" and not result.get("cohorts"):
        return "No months yet."
    if fn in ("growth channel list",):
        channels = result.get("channels") or []
        segmented = (
            [("segment", lambda r: r.get("segment") or "all")] if any(r.get("segment") for r in channels) else []
        )
        return _table(
            channels,
            [
                ("slug", "slug"),
                ("name", "name"),
                *segmented,
                ("stage", "stage"),
                ("track", "track"),
                ("owner", "owner_ref"),
                ("budget/mo", "budget_month"),
            ],
        )
    if fn == "growth segment list":
        if not result.get("segments"):
            return "No segments yet: customers' segment labels read as they are."
        return _table(
            result["segments"],
            [
                ("slug", "slug"),
                ("name", "name"),
                ("churn days", "churn_days"),
                ("revenue/mo", "revenue_month"),
                ("margin %", "margin_pct"),
                ("channels", lambda r: ", ".join(r.get("channels") or [])),
                ("rule", "customer_rule"),
            ],
        )
    if fn == "growth source list":
        text = _table(
            result.get("sources") or [],
            [
                ("id", "id"),
                ("truth for", "truth_for"),
                ("system", "system"),
                ("reach", lambda r: f"{r.get('reach_kind')}:{r.get('reach_ref') or ''}".rstrip(":")),
                ("may", "may"),
                ("fills", lambda r: ", ".join(r.get("fills") or []) or "typed by hand"),
                ("health", lambda r: _source_health(r)),
            ],
        )
        conflicts = result.get("conflicts") or []
        return text + ("\n\nConflicts:\n" + "\n".join(_plain(conflicts)) if conflicts else "")
    if fn in ("growth source push", "growth source sync", "growth source run"):
        return _source_run(result)
    if fn in ("growth cohort list", "growth economics") and "by" in result and "cohorts" in result:
        return computed_text(result)
    if fn == "growth channel show" and "changed" in result:
        return channel_brief_text(result)
    if fn == "growth segment show":
        return segment_brief_text(result)
    if fn == "growth customers load":
        lines = [f"{result.get('customers')} customers loaded ({result.get('spells')} spells)."]
        if result.get("removed"):
            lines.append(f"{result['removed']} customers the last load had are gone.")
        if result.get("unknown_channel"):
            lines.append(f"{result['unknown_channel']} have no Growth channel and count as Unknown.")
        lines.append(
            _table(
                result.get("new_by_month") or [],
                [("month", "month"), ("channel", "channel"), ("new", "new_customers")],
            )
        )
        return "\n".join(lines)
    if fn == "growth customers delete":
        return f"{result.get('deleted', 0)} customers deleted; the figures fall back to typed values."
    if fn == "growth source campaigns":
        accounts = ", ".join(str(a.get("label") or a.get("account")) for a in result.get("accounts") or [])
        return f"From Finance: {accounts or 'no ad account'}. Unmapped spend counts on Unknown.\n" + _table(
            result.get("campaigns") or [],
            [
                ("key", "key"),
                ("campaign", "name"),
                ("month", "last_month"),
                ("spend", "last_month_spend"),
            ],
        )
    if fn == "growth economics":
        rows = list(result.get("rows") or []) + ([result["total"]] if result.get("total") else [])
        head = f"Month: {result.get('month') or 'none yet'}"
        return (
            head
            + "\n"
            + _table(
                rows,
                [
                    ("channel", "name"),
                    ("spend", "spend"),
                    ("bot", "bot_cost"),
                    ("new", "new_customers"),
                    ("CAC", "cac"),
                    ("months", "expected_months"),
                    ("LTV", "ltv"),
                    ("LTV:CAC", "ltv_cac"),
                    ("payback", "payback_months"),
                ],
            )
        )
    if fn == "growth cohort list":
        return _table(
            result.get("cohorts") or [],
            [
                ("month", "month"),
                ("channel", lambda r: r.get("channel") or "unknown"),
                ("spend", "spend"),
                ("bot", "bot_cost"),
                ("new", "new_customers"),
                ("d30", "kept_d30"),
                ("d90", "kept_d90"),
                ("d180", "kept_d180"),
                ("quality", "quality"),
            ],
        )
    return "\n".join(_plain(result)) or "Nothing yet."


def _num(value, pct=False, money=False):
    if value is None:
        return "not recorded"
    text = f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
    return ("$" + text) if money else (text + "%") if pct else text


_MONEY, _PCT = ("spend", "cac", "ltv"), ("kept_d30", "kept_d90")


def _change_lines(figures):
    out = []
    for f in figures:
        money, pct = f["figure"] in _MONEY, f["figure"] in _PCT
        if not f.get("recorded"):
            out.append(f"  {f['name']}: not recorded")
            continue
        diff = f.get("diff") or 0
        sign = "+" if diff > 0 else "-" if diff < 0 else ""
        tail = f", {f['pct']:+g}%" if f.get("pct") is not None else ""
        out.append(
            f"  {f['name']} {_num(f['before'], pct, money)} -> {_num(f['value'], pct, money)}"
            f" ({sign}{_num(abs(diff), pct, money)}{tail})"
        )
        for e in f.get("beside") or []:
            out.append(f"    {str(e.get('at'))[:10]} {e.get('text')}")
        for gap in f.get("data_gap") or []:
            out.append(f"    {gap}")
        if f.get("note") and f.get("recorded") and diff:
            out.append(f"    {f['note']}")
    return out


def channel_brief_text(r):
    """`tico growth channel show <slug>`: its KPI against target, 6 months, what changed and what lines up with it, its
    tests, and how fresh its sources are (backend/modules/growth/growth_brief.py)."""
    owner = r.get("owner_ref") or "no owner"
    budget = f" · budget {_num(r['budget_month'], money=True)}/mo" if r.get("budget_month") is not None else ""
    lines = [f"{r.get('name')} · {r.get('stage')} · owner {owner}{budget}", ""]
    k = r.get("kpi") or {}
    if not k.get("linked"):
        lines.append(f"KPI  {k.get('text')} Link one: {k.get('fix')} ({k.get('who_may')} may).")
    elif k.get("hidden"):
        lines.append(f"KPI  {k.get('text')}")
    else:
        at = str(k.get("at") or "")[:10]
        value = "no reading yet" if k.get("value") is None else f"{_num(k['value'])}{k.get('unit') or ''} on {at}"
        judged = (
            f"target {k['target'].lstrip('→ ')} · {str(k.get('colour') or '').upper()}"
            if k.get("target")
            else k.get("text")
        )
        lines += [f"KPI  {k.get('name')}", f"     {value} · {judged}"]
    g = r.get("guardrail")
    if g and not g.get("hidden"):
        state = "OVER" if g.get("breached") else "ok"
        lines.append(f"Guardrail  {g.get('name')}: {_num(g.get('value'))} (max {_num(g.get('max'))}) · {state}")
    lines.append("")
    months = r.get("months") or []
    if months:
        lines.append(
            _table(
                months,
                [
                    ("Month", "month"),
                    ("Spend", lambda m: _num(m.get("spend"), money=True)),
                    ("New", lambda m: _num(m.get("new_customers"))),
                    ("CAC", lambda m: _num(m.get("cac"), money=True)),
                    ("Kept30", lambda m: _num(m.get("kept_d30"), pct=True)),
                    ("LTV:CAC", lambda m: _num(m.get("ltv_cac"))),
                    ("Quality", "quality"),
                ],
            )
        )
    else:
        lines.append("No months yet.")
    ch = r.get("changed") or {}
    if ch.get("month"):
        lines += ["", f"Changed ({ch['month']} vs {ch['before']}), with what lines up"]
        lines += _change_lines(ch.get("figures") or [])
        for e in ch.get("events") or []:
            if e.get("kind") == "crossing":
                lines.append(f"  {str(e.get('at'))[:10]} {e.get('text')}")
    t = r.get("tests") or {}
    lines.append("")
    running = [f'"{x["title"]}" ({x["stage"]}) since {str(x["started"])[:10]}' for x in t.get("open") or []]
    done = [
        f'"{x["title"]}" {x["outcome"]} {str(x["at"])[:10]}' + (f", result:{x['result']}" if x.get("result") else "")
        for x in t.get("finished") or []
    ]
    lines.append("Tests  " + ("; ".join(running) if running else "none open"))
    if done:
        lines.append("       Finished: " + "; ".join(done))
    src = r.get("sources") or {}
    lines.append("")
    rows = src.get("sources") or []
    if not rows:
        lines.append("Sources  none: its numbers are typed by hand")
    for i, s in enumerate(rows):
        good = str(s.get("last_good") or "never")[:10]
        state = "STALE" if s.get("stale") else s.get("health")
        lines.append(f"{'Sources' if i == 0 else '       '}  {s.get('name')}: last good {good} · {state}")
    if src.get("newest_month_stale"):
        lines.append(f"         Newest month {src.get('newest_month')} is more than 45 days old: STALE")
    alerts = r.get("alerts") or []
    if alerts:
        lines += ["", "Open alerts"] + [f"  {a['title']} ({a['task_id']})" for a in alerts]
    return "\n".join(lines)


def segment_brief_text(r):
    """`tico growth segment show <label>`: 6 months from customer facts and the change from the month before."""
    lines = [f"Segment {r.get('name') or r.get('segment')} · {r.get('spend')}"]
    if r.get("customer_rule"):
        lines.append(f"Customer: {r['customer_rule']}")
    if r.get("churn_days"):
        lines.append(f"Churn waits {r['churn_days']} days, so each retention day fills that much later.")
    if "channels" in r:
        lines.append("Channels: " + (", ".join(r["channels"]) or "none; company-wide spend loads by share"))
    health = r.get("health") or {}
    if health.get("no_segment") or health.get("mismatch"):
        lines.append(
            f"Health: {health.get('no_segment', 0)} customers with no segment, "
            f"{health.get('mismatch', 0)} in a segment their channel's spend is not for."
        )
    lines.append("")
    months = r.get("months") or []
    money = [
        (head, key)
        for head, key in (
            ("CAC", "cac"),
            ("Loaded", "cac_loaded"),
            ("Net90", "ltv_observed_d90"),
            ("Net180", "ltv_observed_d180"),
            ("Net365", "ltv_observed_d365"),
        )
        if any(key in m for m in months)
    ]
    if r.get("counts_only"):
        lines.append(f"Under the minimum cohort ({r.get('min_cohort')}): counts only.")
        lines.append(
            _table(
                months,
                [("Month", "month"), ("New", lambda m: _num(m.get("new_customers"))), *_money_cols(money)],
            )
        )
    else:
        lines.append(
            _table(
                months,
                [
                    ("Month", "month"),
                    ("New", lambda m: _num(m.get("new_customers"))),
                    ("Kept30", lambda m: "too few" if m.get("too_few") else _num(m.get("kept_d30"), pct=True)),
                    ("Kept90", lambda m: "too few" if m.get("too_few") else _num(m.get("kept_d90"), pct=True)),
                    ("LTV", lambda m: "too few" if m.get("too_few") else _num(m.get("ltv"), money=True)),
                    *_money_cols(money),
                ],
            )
        )
    ch = r.get("changed") or {}
    if ch.get("figures"):
        lines += ["", f"Changed ({ch.get('month')} vs the month before)"] + _change_lines(ch["figures"])
    return "\n".join(lines)


def _money_cols(cols):
    """A segment's month: each CAC or observed LTV in dollars, or its status where it has no value."""

    def cell(key):
        def show(m):
            if m.get(key) is not None:
                return _num(m[key], money=True)
            return (m.get("status") or {}).get(key, "").replace("_", " ")

        return show

    return [(head, cell(key)) for head, key in cols]


def _retention_cell(figure):
    """One retention figure as a person reads it: 79% (56/71), 12 of 19 (too few for a rate), not yet 2026-12-29."""
    status = figure.get("status")
    if status == "not_yet":
        return f"not yet {figure.get('fills_on')}"
    if status == "too_few":
        return f"{figure.get('count')} of {figure.get('denominator')}"
    if figure.get("value") is None:
        return ""
    return f"{figure['value']:g}% ({figure.get('count')}/{figure.get('denominator')})"


def _value_cell(figure):
    status = figure.get("status")
    if status == "ok":
        value = figure.get("value")
        return "" if value is None else f"{value:g}"
    return {
        "too_few": "too few",
        "not_split": "not split",
        "spend_monthly": "spend is monthly",
        "not_yet": "not yet",
        "no_spend": "",
        "missing": "",
    }.get(status, "")


def computed_text(result):
    """`tico growth cohort list|economics --by ... --grain ...`: the computed cohorts as a table, then the notes, then
    with --customers each retention figure's rule and, for those who may see them, the keys."""
    cut = result.get("by") or "channel"
    rows = result.get("cohorts") or []
    if not rows:
        return "No customer facts yet: load them with tico growth customers load <file>."
    table = _table(
        rows,
        [
            ("period", "period"),
            (cut, lambda r: r.get("value") if r.get("value") is not None else "none"),
            ("new", lambda r: r["new_customers"].get("value")),
            ("day 30", lambda r: _retention_cell(r["kept_d30"])),
            ("day 90", lambda r: _retention_cell(r["kept_d90"])),
            ("day 180", lambda r: _retention_cell(r["kept_d180"])),
            ("LTV", lambda r: _value_cell(r["ltv"])),
            ("CAC", lambda r: _value_cell(r["cac"])),
            *([("loaded CAC", lambda r: _value_cell(r["cac_loaded"]))] if any("cac_loaded" in r for r in rows) else []),
            ("payback", lambda r: _value_cell(r["payback_months"])),
            ("source", lambda r: "computed"),
        ],
    )
    notes = []
    if any(r.get("too_few") for r in rows):
        notes.append(f"Under {result.get('min_cohort')} customers a cohort shows counts only: too few for a rate.")
    if result.get("cac_note"):
        notes.append(f"CAC and payback are per channel: {result['cac_note']}.")
    if any("cac_loaded" in r for r in rows):
        notes.append(
            "CAC is the segment's channels' spend; loaded CAC adds company-wide spend by its share of new customers."
        )
    health = result.get("health") or {}
    if health.get("no_segment") or health.get("mismatch"):
        notes.append(
            f"{health.get('no_segment', 0)} customers have no segment; "
            f"{health.get('mismatch', 0)} are in a segment their channel's spend is not for."
        )
    lines = [table, *notes]
    for r in rows:
        for window in (30, 90, 180):
            figure = r.get(f"kept_d{window}") or {}
            if not figure.get("rule"):
                continue
            lines.append("")
            lines.append(f"{r['period']} {r.get('value') or 'none'} day {window}: {_retention_cell(figure)}")
            lines.append("  " + figure["rule"])
            who = figure.get("customers")
            if who:
                lines.append(f"  still customers ({len(who['still'])}): " + " ".join(who["still"]))
                lines.append(
                    f"  churned by day {window} ({len(who['churned'])}): "
                    + " ".join(f"{c['key']} ({c['churned']})" for c in who["churned"])
                )
    if any(r.get("kept_d30", {}).get("rule") for r in rows) and not result.get("keys_visible"):
        lines.append("")
        lines.append("Customer keys show only to the owner, admins and the people they name in key_readers.")
    return "\n".join(lines)


def _entity_line(row):
    """One entity in a list: its id, name and status, and the link keys it has to us (customer_of ...)."""
    keys = " ".join(row.get("links_to_us") or [])
    return f"{row['id']}  {row['name']}  {row['status']}" + (f"  [{keys}]" if keys else "")


def contacts_text(fn, result):
    """`--text` for Contacts reads: a short summary, one line per entity, or a card. Any other command prints JSON."""
    if fn == "contacts self":
        lines = [result["name"] + (f" ({result['primary_domain']})" if result.get("primary_domain") else "")]
        if result.get("operates_in"):
            lines.append("operates in: " + ", ".join(place["name"] for place in result["operates_in"]))
        lines.append(
            "obligations: " + ("none yet" if not result.get("obligations") else str(len(result["obligations"])))
        )
        return "\n".join(lines)
    if fn == "contacts find":
        lines = [_entity_line(row) for row in result.get("rows", [])] or ["(none you can see)"]
        if result.get("next"):
            lines.append(f"more: --after {result['next']}")
        return "\n".join(lines)
    if fn == "contacts get":
        if result.get("ambiguous"):
            return f"{result['ref']} matches {len(result['matches'])} entities; name one by id:\n" + "\n".join(
                _entity_line(row) for row in result["matches"]
            )
        lines = [f"{result['name']} ({result['type']}) {result['id']}"]
        for key, value in sorted(result.get("values", {}).items()):
            for item in value if isinstance(value, list) else [value]:
                lines.append(f"  {key}: {item['value']} (from {item['source_type']}, {str(item['updated_at'])[:10]})")
        for link in result.get("links", []):
            lines.append(f"  {link['link_key']}: {link['other_name']} ({link['other_type']})")
        for ref in result.get("refs", []):
            lines.append(f"  in {ref['system']}: {ref['external_type']} {ref['external_id']}")
        for note in result.get("notes", []):
            lines.append(f"  note ({note['audience']}, {note['author_key']}): {note['body']}")
        return "\n".join(lines)
    return json.dumps(result, indent=2)
