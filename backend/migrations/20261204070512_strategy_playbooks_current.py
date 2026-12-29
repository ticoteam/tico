"""The Strategy Owner's stock routine texts move off the ladder and Lenses.

Its KPI pass and Monday review were seeded once, with the whole playbook text stored on the routine (`schedules.playbook`)
and, once routines became automations, on the automation's Bot turn (`steps[].prompt`, in `automations.flow` and the
current `automation_versions` row). Seeding never writes a routine the bot already has, so a company built before this
release keeps text that calls levels, `tico goal strategy-bot`, `tico lens`, recoveries and deleted playbooks.

A text is replaced only when it is, byte for byte (or with its outer whitespace trimmed), one of the stock texts an
earlier release shipped that names them (`LEGACY`, by SHA-256): an edited text is the owner's and stays. Only the text
changes: the timing, the switch, the trigger and the version number stay as they are. Running this again changes
nothing: the new texts are not in `LEGACY`.
"""

import hashlib
import json

KPI_PASS = '# KPI pass\n\nThe daily routine. One pass over every KPI that is due, then the status pass. Nothing here needs a human unless\na step says so.\n\nInputs: `tico kpi list`, the `kpis/<slug>/` folder of each due KPI, and the source tools declared in `tools:`.\n\n1. `tico kpi list` for every KPI. Skip any whose id starts with `auto:` (Tico computes those). Note each one\'s\n   `cadence`, `freshness`, `definition_version`, `slug` and latest reading.\n2. A KPI is due when its latest reading\'s period has ended and the next period has ended too. A KPI with no folder\n   yet is `playbooks/new-kpi.md`, not this pass. A KPI that is not due needs no source task and no report line.\n3. For each due KPI, with a budget of 3 minutes:\n   - Read `kpis/<slug>/definition.md` and compare its version with the KPI\'s `definition_version`. If Tico is\n     newer, the computation is out of date: report it, skip the KPI, and follow `playbooks/new-kpi.md` next.\n   - Run the known-values check first. A mismatch is a failure: skip the KPI and report it.\n   - A value far outside the KPI\'s recent range, or one its definition cannot explain, is checked against its source before it\n     is posted. A surprising number is investigated, not published.\n   - Compute the value for the period that just ended. Post it:\n     `tico kpi log <kpi-id> <value> "<how it was computed>" --period-start D --period-end D --evidence "<link or note>" --quality measured --definition-version N`.\n     Evidence is a link to the query, the dashboard or the file that shows the inputs. Use `--quality partial`\n     when the period is not complete and `estimate` when a source was unavailable and you used a stand-in; say\n     which in the note.\n   - A wrong earlier reading is corrected with `--supersedes <reading id>` and a note saying what changed. Never\n     edit history and never post a second reading for the same period without it.\n4. Data missing, a source down, or the budget spent: post nothing for that KPI. Never post a zero for missing\n   data. Add one line to the report: the KPI, what was missing, and how long it has been.\n5. A KPI that fails twice in a row is a question for its owner: one task (`tico task create --owner <owner>`) that says what\n   failed and what you need, after `tico task list` shows there is not one already.\n6. When every due KPI is done or reported, follow `playbooks/status-pass.md`, then `playbooks/check-ins.md` for a goal\n   that turned yellow or red in this run\'s status pass only; a goal already red before the run is not a new question.\n7. Final message, plain: readings posted (KPI, value, period), stale or missing, failures with the reason, and\n   suggestions on overridden goals. Commit the repository and note progress on the task.\n\n**Done when:** every due KPI is posted, or reported as missing or failed with the reason, and the status pass has run.\n'

WEEKLY_REVIEW = '# Weekly goals review\n\nA short message to the team owner, and to the Chief of Staff if the team has one (`tico team show` shows the\nbots; use the one that owns the weekly brief). Under 200 words. It is the Monday note to the owner, who starts or\npauses this routine in Routines. Leave the routine as it is.\n\nInputs: `tico goal list --all`, `tico proposal list`, the week\'s pass reports and `tico strategy show`.\n\nRun `playbooks/goals-make-sense.md` first, so the proposals it files are in the list. Facts first, then\ninterpretation, labelled:\n1. **Red**: each red goal, its reason line, and how long it has been red.\n2. **Stale or missing**: each KPI without a fresh reading, since when, and why (from the pass reports).\n3. **Suggestions**: colours a human set that the arithmetic disagrees with.\n4. **What owners said**: check-ins from the last 7 days, in their words, marked as their words.\n5. **Needs a decision**: `tico proposal list` pending, one line each.\n6. First, one line on the strategy: the live version, or that there is none yet\n   (`tico strategy show`), and how many goals with no bet still have no Why line. Then each active bet with no\n   KPI-backed goal, and each bet whose health is gray (`goals_by_bet`, `health_by_bet`), one line each, with the\n   goal and KPI you would suggest; a bet in both is one line, and none is a line too. When there is a version\n   and `proof_since` in `tico strategy show` is null (How we know they want it is empty) or more than 30 days ago,\n   run `playbooks/keep-proof-current.md` first, then add one line: how old it is, and that a proposal is in Needs you,\n   one was already waiting, or nothing new was found.\nSay plainly when nothing needs attention. Send it with `tico message send <person> "<text>"`, and to the Chief of Staff\nthe same text. Nothing goes outside the team.\n\n**Done when:** the note is sent to the owner (and to the Chief of Staff, if the team has one), under 200 words.\n'

# SHA-256 of each stock text an earlier release seeded that names the ladder or Lenses, and its text now.
LEGACY = {
    **dict.fromkeys(
        (
            "a919f36f52576c3ce86f94b73210ef1f92c6d61ada5273e8779bd59fef151509",
            "f5a2044fcbc6dc5219368b7a0c6fca22cccc526e56910a68e300a804c10cbeae",
            "be9c0a96118bb7d1496c3bdf0defa2f3960dbd7509c7f0e7d0435d08cbf591f3",
            "70799d7b06547d9027acc2b1d714784529269368c4362b79770bcb5e6d1ae8fc",
            "9badeb9ea0a980999d1a1a91f1f9d48df1918477cf0202f3536280d4cc63b036",
            "7806e0f8a7c27d7170951234923c4e84909c2ff0958294f01960ac2f08700244",
            "379449a29cef1d734ddd0b30a53318c5740e127d3f62df1ee9aa58ad7cfde740",
            "814a6d48ce1644f4b44c883b86d1362e10bdea9d7d5b27d101f4cc35031e9244",
            "a94b11ffc0f7fab9fcc898a20f56d8ec8c12b7a635aa3f5a93a909888ec4849e",
            "4308dfa2ab540bb7d7455a2776977e830df920d93a8e3998fbdfa6f3c0b3434f",
            "f6c3f03a91f778dc89ee6ec330dd5b02f3ae3dda3891a4b781b41a3e7fd6fa3f",
            "d6e95dbe1669a02f1c9d239af2d84bf833f9896d85af90a9e0ed27ce83f8f2a2",
        ),
        KPI_PASS,
    ),
    **dict.fromkeys(
        (
            "85069e6b0b0269264135209604d42643fb3ed723bbf764335a66c4661b5efa67",
            "ae2a416a6a7cc6106a6b737e91fa3bcb185af5ed99bb6c8fd1a5037ed8ac902d",
            "fd397894f88cb171a586268434cba8b2702274388dc0be5e7be74ebddca44cfd",
            "fb2fe78c14bb7cc1350274986805149e64b731891df90117cd9122196481060d",
            "ee17386ece812f2f9cc8d6f91891db07e7187b29596618e968113ac86b9fc477",
            "766089e65407e0abb7ad299af5c65a62d928ee69dbd891ec1eb5a87e8c4c2609",
            "c05364cb328b6138203c62f94b6758b09620ff1cf2f976e6516888f94f76eace",
            "9b27e8c6f1509153b0659ccca34c7de8e245bff8e80b7fef9f6691e18a2070cc",
            "ab7fcb7cf9b6b953d9caed324095ce08b671c1fcce585d891286f65cc16199e0",
            "d14c7a8896619d52c7e4d2133b98bfcd52c3b1ef5ae4229e84aedcc576f55788",
            "d38b6b95b85836fd44bb656e35123dc4d8092252d2f2a2eccc0e462ec6009bda",
            "d6e054a6a4a55136df8713f2762d74c6aa70dcaf9721f6e110e4d46d2197098b",
            "a1194fbf3301860add86d909c1198bf8389ec0d86b9a9be2060670700e3ff9b9",
            "b4da4677a0bc52d8319878d16d27067e6c008d90ae4fec72ac226a582a027a84",
            "79b816774bcdfe5095d6c372004dcc94b2f1ca15a87e537427e4d6f8f22059a3",
            "bbcf4f53ebdd7b53ea3756a79a86125fca694e1889fb0e438afb09c8583dae3a",
            "253d3a9580282fc424d3a860a151e0bc53583e7b6f6b4d222ffb11b15fd05019",
            "805f253e04e8b5ff07cbacd909a64b13563c9dd058f8c5e5efadb39ad5966564",
            "bb9845f1ba9d80fd42a56ff35b686f7d0b45cb66a9909488d1a4fcdca9562ffd",
            "f0c9afee4ff7c9b27907212921652dfb4c07bccb4b60bd0383105efe20759e65",
            "e30e13dd1789f279d26cc75a92481d3e3ac5ccba26758b2f034ca854129b00f7",
            "5c3270ee2e353c4327a6ac585ddcd9f679a13b28c94f56fbe5ccfaa9009520e6",
            "7db79b7c11152666a1362a7bbac1d51386221b2967d34e95336fbf3a69ecdde3",
            "df8154b0b2ed419c86b49dbeb107aa7717c88ef0996f5fdf621b324871e3ee58",
            "766ce452c351a5bc148bc02157a52a40b490067583c8139b42fd62c6d04355b6",
            "4a1dee144c7ea447cfbe4f74b6e7e667adaf21f443611730309cf792ef116681",
            "788d5f1c9be92248a1fdc07d939a289908446eaae04af6b2a926a65ab6588bb2",
            "65969f8a488892256741bf2b86df3633932e3ff53adcdc520077f0c65a9556fe",
            "43fd757be248fd97e827c43fb0456fe1d4c345612879ade23ae1b221a922ee2c",
            "b26c078579e6e786aa4e8ffe9c4e5604d825c594548c1eb37d7d2b26d86fbb00",
        ),
        WEEKLY_REVIEW,
    ),
}


def _now_text(text):
    if not isinstance(text, str):
        return None
    for form in (text, text.strip()):
        found = LEGACY.get(hashlib.sha256(form.encode()).hexdigest())
        if found:
            return found
    return None


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _flow_now(raw):
    """The flow with each stock Bot turn's prompt replaced, or None when none is."""
    try:
        flow = json.loads(raw)
    except (TypeError, ValueError):
        return None
    changed = False

    def walk(steps):
        nonlocal changed
        for step in steps if isinstance(steps, list) else ():
            if not isinstance(step, dict):
                continue
            if step.get("type") == "bot_turn" and (text := _now_text(step.get("prompt"))):
                step["prompt"] = text
                changed = True
            for value in step.values():
                if isinstance(value, list):
                    walk(value)

    walk(flow.get("steps") if isinstance(flow, dict) else None)
    return json.dumps(flow) if changed else None


def up(conn):
    tables = _tables(conn)
    if "schedules" in tables:
        for sid, text in conn.execute("SELECT id, playbook FROM schedules").fetchall():
            if now := _now_text(text):
                conn.execute("UPDATE schedules SET playbook=? WHERE id=?", (now, sid))
    if "automations" not in tables:
        return
    versions = "automation_versions" in tables
    for aid, raw, version in conn.execute("SELECT id, flow, version FROM automations").fetchall():
        if now := _flow_now(raw):
            conn.execute("UPDATE automations SET flow=? WHERE id=?", (now, aid))
        if not versions:
            continue
        # The current version reads as the automation does; older versions are history and stay as they were.
        row = conn.execute(
            "SELECT flow FROM automation_versions WHERE automation_id=? AND n=? AND status='active'", (aid, version)
        ).fetchone()
        if row and (now := _flow_now(row[0])):
            conn.execute("UPDATE automation_versions SET flow=? WHERE automation_id=? AND n=?", (now, aid, version))
