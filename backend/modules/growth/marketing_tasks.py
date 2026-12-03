"""Marketing and growth ideas. An idea is a General task with a label that says where it is. Channels are
`channel:<slug>` labels, and the department is the task's team. An idea that worked and stays is done; one that
failed, was inconclusive or was stopped is closed, with the note saying which. A Growth pipeline comes with the Product
pipeline.
"""

# Where an idea is, and the labels that say so, in the order an idea goes. Bots use either family (templates/catalog).
STAGES = (
    ("idea", ("growth:ideas", "idea:on-deck")),
    ("building", ("idea:in-development",)),
    ("testing", ("growth:running", "idea:live")),
    ("scaling", ("idea:working",)),
    ("measuring", ("growth:measuring",)),
    ("paused", ("idea:paused",)),
)
LABELS = {label: stage for stage, labels in STAGES for label in labels}
# A test starts when an idea takes one of these labels.
STARTED = ("growth:running", "idea:live")

# The same stages as the Growth pipelines name them (pipeline_presets_more): an open task in a pipeline made from one of
# these presets is a test wherever it stands, labelled or not, and its stage wins over its labels. A preset stage keeps
# its id `<preset>-<key>`; the 0.6.0-rc.3 Experiments also had On deck and Measuring. A stage a company added reads as
# the preset's first.
EXPERIMENTS, MONITORING = "growth-experiments", "growth-monitoring"
PIPELINE_STAGES = {
    EXPERIMENTS: (
        ("ideas", "idea"),
        ("on-deck", "idea"),
        ("building", "building"),
        ("running", "testing"),
        ("measuring", "measuring"),
    ),
    MONITORING: (("watching", "scaling"), ("slipping", "scaling")),
}
# A test starts when it moves into Running, and Monitoring's Slipping is marked on the board.
RUNNING, SLIPPING = "running", "slipping"
# What a finished Experiments task found (its Results page tags it).
RESULTS = ("result:failed", "result:worked-once", "result:watching")


def stage_key(preset, pipeline_id, stage_id):
    """The preset's key for a Growth pipeline's stage (`running`, `slipping`...), or None for one a company added."""
    for key, _stage in PIPELINE_STAGES.get(preset, ()):
        if stage_id in (f"{pipeline_id}-{key}", f"{preset}-{key}"):
            return key
    return None


def pipeline_stage(preset, pipeline_id, stage_id):
    """Where a task in a Growth pipeline's work stage is, as the labels say it (idea, building, testing...)."""
    key = stage_key(preset, pipeline_id, stage_id)
    pairs = PIPELINE_STAGES[preset]
    return next((stage for k, stage in pairs if k == key), pairs[0][1])


# The old Marketing task type, by its id and names. Only the shipped migration 0035_growth_rethink reads them.
TYPE_ID = "idea"
TYPE_NAMES = ("Marketing", "Idea", "Growth idea")


def open_tasks(ctx):
    """The open marketing tasks the reader may read, for the Growth page's cards (backend/cards.py marketing_tasks,
    whose `ctx` it reads with): each with its stage (idea, building, testing, scaling, measuring or paused), owner and
    channel slugs, most recently updated first. A task in a work stage of the Growth Experiments or Growth Monitoring
    pipeline stands where that stage says; any other stands at the furthest of its idea labels. A task with both is
    listed once, at its pipeline stage."""
    order = [stage for stage, _labels in STAGES]
    marks = ",".join("?" * len(LABELS))
    presets = ",".join("?" * len(PIPELINE_STAGES))
    visible = ctx.visible()
    found = {}

    def task_of(r):
        return found.setdefault(
            r["id"],
            {
                "id": r["id"],
                "title": r["title"] or "",
                "owner_id": r["owner_id"],
                "stage": None,
                "updated_at": r["updated_at"] or "",
                "channels": [],
            },
        )

    piped = set()
    for r in ctx.c.execute(
        "SELECT t.id, t.title, t.owner_id, t.updated_at, t.stage_id, p.id AS pipeline_id, p.preset FROM tasks t "
        "JOIN stages s ON s.id=t.stage_id JOIN pipelines p ON p.id=s.pipeline_id "
        f"WHERE t.status='open' AND s.kind='work' AND p.preset IN ({presets}) "
        f"AND t.id IN (SELECT id FROM tasks WHERE {visible})",
        tuple(PIPELINE_STAGES),
    ):
        task = task_of(r)
        task["stage"] = pipeline_stage(r["preset"], r["pipeline_id"], r["stage_id"])
        if stage_key(r["preset"], r["pipeline_id"], r["stage_id"]) == SLIPPING:
            task["slipping"] = True
        piped.add(r["id"])
    for r in ctx.c.execute(
        "SELECT t.id, t.title, t.owner_id, t.updated_at, tg.key FROM tasks t "
        "JOIN task_tags tt ON tt.task_id=t.id JOIN tags tg ON tg.id=tt.tag_id "
        f"WHERE t.status='open' AND (tg.key IN ({marks}) OR tg.key LIKE 'channel:%') "
        "AND t.id IN (SELECT x.task_id FROM task_tags x JOIN tags g ON g.id=x.tag_id "
        f"WHERE g.key IN ({marks})) AND t.id IN (SELECT id FROM tasks WHERE {visible}) ORDER BY t.id, tg.key",
        (*LABELS, *LABELS),
    ):
        task = task_of(r)
        if r["key"] in LABELS:
            stage = LABELS[r["key"]]
            if r["id"] not in piped and (task["stage"] is None or order.index(stage) > order.index(task["stage"])):
                task["stage"] = stage
        else:
            task["channels"].append(r["key"][len("channel:") :])
    # A pipeline task with no stage label: its channels, read on their own.
    bare = [tid for tid in piped if not found[tid]["channels"]]
    for i in range(0, len(bare), 500):
        part = bare[i : i + 500]
        for tid, key in ctx.c.execute(
            "SELECT tt.task_id, tg.key FROM task_tags tt JOIN tags tg ON tg.id=tt.tag_id "
            f"WHERE tt.task_id IN ({','.join('?' * len(part))}) AND tg.key LIKE 'channel:%' ORDER BY tg.key",
            part,
        ):
            found[tid]["channels"].append(key[len("channel:") :])
    return sorted(found.values(), key=lambda t: (t["updated_at"], t["id"]), reverse=True)
