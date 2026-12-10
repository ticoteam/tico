import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useState, type ReactElement } from "react";
import { run, type Result } from "@/actions";
import { copyText } from "@/lib/clipboard";
import { meQuery, useActorIdentity, useIdentities } from "@/data";
import { Avatar } from "@/kit/Avatar";
import { Button } from "@/kit/Button";
import { Dialog } from "@/kit/Dialog";
import { Field } from "@/kit/Field";
import { Menu, MenuItem, MenuRule, MenuSub } from "@/kit/Menu";
import { toast } from "@/kit/Toast";
import { Select } from "@/kit/Select";
import { PageMore } from "@/pagekinds";
import { pipelinesQuery } from "@/features/tasks/routing";
import { whoHref } from "@/features/team/routing";
import {
  DETAILS,
  failedToast,
  reasonOf,
  refusalOf,
  tabAddress,
  type Refusal,
} from "./model";
import { Mark } from "./parts";
import { retiredStagesQuery, type TaskData } from "./queries";
import { TaskRulesPanel } from "./TaskRulesPanel";

/* The head's controls: moves between stages (the stage sheet's, StageSheet.tsx) with their "Move anyway" and
   "Reopen it?", the owner menu, and "⋯" with the rest. */

/** Whether this open task finishes quietly by default, so "Notify me when done" changes what reaches Inbox. */
export const supportsNotifyDone = (t: Pick<TaskData, "status" | "pipeline_id" | "routine">): boolean =>
  t.status === "open" && ((!!t.pipeline_id && t.pipeline_id !== "general") || !!t.routine);

/** Toggle "Notify me when done" with a confirmation toast and Undo. */
export async function toggleNotifyDone(t: Pick<TaskData, "id" | "notify_done">) {
  const next = !t.notify_done;
  const r = await run("task.notifyDone", { task: t.id, on: next }, { via: "click" });
  if (!r.ok) return failed(r);
  toast({
    text: next ? "You'll hear when this is done" : "Done notifications off",
    action: {
      label: "Undo",
      run: () =>
        void run("task.notifyDone", { task: t.id, on: !next }, { via: "click" }).then((u) =>
          u.ok ? undefined : failed(u),
        ),
    },
  });
}

const failed = (r: Result, action?: { label: string; run: () => void }) =>
  toast({ ...failedToast(r), ...(action && { action }) });

/** The task's pipeline's stages, in order. */
export function useStages(t: TaskData) {
  const id = t.pipeline_id ?? "";
  const stages = useQuery({
    ...pipelinesQuery,
    select: (pipelines) => pipelines.find((p) => p.id === id)?.stages,
  });
  const retired = useQuery({
    ...retiredStagesQuery(id),
    enabled: !!id && stages.isSuccess && !stages.data,
  });
  return stages.data ?? retired.data ?? [];
}

interface Held {
  to: string;
  name: string;
  refusal: Refusal;
}

/** A move to a stage, Done or Closed: one the stage refused for what is missing opens "Move anyway" (with a reason);
    any other refusal says why in a toast. `dialogs` draws what it opened. */
export function useMove(t: TaskData) {
  const [held, setHeld] = useState<Held | null>(null);
  const move = async (to: string, name: string): Promise<boolean> => {
    const r = await run("task.move", { task: t.id, to }, { via: "click" });
    if (r.ok) return true;
    const refusal = refusalOf(r.error);
    if (refusal.code === "task_not_met") setHeld({ to, name, refusal });
    else failed(r);
    return false;
  };
  const dialogs = held && (
    <MoveAnyway t={t} held={held} onClose={() => setHeld(null)} />
  );
  return { move, dialogs, holding: !!held };
}

/** "Reopen it?": a finished task opens again only with a reason. */
export function ReopenAsk({ t, onClose }: { t: TaskData; onClose: () => void }) {
  const [why, setWhy] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const press = async () => {
    setBusy(true);
    setError("");
    const r = await run(
      "task.move",
      { task: t.id, to: "reopen", why: why.trim() },
      { via: "click" },
    );
    setBusy(false);
    if (r.ok) return onClose();
    setError(reasonOf(r.error));
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Reopen it?"
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={!why.trim() || busy}
            onClick={() => press()}
          >
            Reopen
          </Button>
        </>
      }
    >
      <Field
        label="Why reopen it?"
        area
        autoFocus
        value={why}
        onValueChange={setWhy}
        error={error || undefined}
      />
    </Dialog>
  );
}

/** "Move to Review?": what is missing, as the server said it, and a reason to move past it. A requirement that can't be
    pushed past (a PR merged) stays blocked: the server says so and Move anyway goes. */
export function MoveAnyway({
  t,
  held,
  onClose,
}: {
  t: TaskData;
  held: Held;
  onClose: () => void;
}) {
  const [why, setWhy] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState(held.refusal);
  const [error, setError] = useState("");
  const [blocked, setBlocked] = useState(false);
  const press = async () => {
    setBusy(true);
    setError("");
    const r = await run(
      "task.moveAnyway",
      { task: t.id, to: held.to, why },
      { via: "click" },
    );
    setBusy(false);
    if (r.ok) return onClose();
    const again = refusalOf(r.error);
    if (again.code === "task_no_push_past") setBlocked(true);
    // a refusal naming what is missing heads the dialog in place of the first; any other says why under the reason
    if (again.missing.length) setRefusal(again);
    else setError(again.reason);
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Move to ${held.name}?`}
      description={refusal.reason}
      actions={
        <>
          <Button onClick={onClose}>{blocked ? "Close" : "Cancel"}</Button>
          {!blocked && (
            <Button
              variant="primary"
              busy={busy}
              disabled={!why.trim() || busy}
              onClick={() => press()}
            >
              Move anyway
            </Button>
          )}
        </>
      }
    >
      {refusal.missing.map((m) => (
        <div key={m} className="dt-line">
          <Mark met={false} />
          <span className="dt-text">{m}</span>
        </div>
      ))}
      {!blocked && (
        <Field label="Why" area autoFocus value={why} onValueChange={setWhy} />
      )}
      {error && <p className="an-err">{error}</p>}
    </Dialog>
  );
}

/** "Move to <pipeline>": the stage it lands on there and why, then it moves. */
export function MoveToPipeline({
  t,
  to,
  onClose,
}: {
  t: TaskData;
  to: { pipeline: string; name: string };
  onClose: () => void;
}) {
  const pipelines = useQuery(pipelinesQuery).data ?? [];
  const stagesTo =
    pipelines.find((p) => p.id === to.pipeline)?.stages.filter((s) => !s.side) ??
    [];
  const [stage, setStage] = useState<string | null>(null);
  const [why, setWhy] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const press = async () => {
    setBusy(true);
    setError("");
    const r = await run(
      "task.moveTo",
      {
        task: t.id,
        pipeline: to.pipeline,
        ...(stage && { stage }),
        ...(why.trim() && { why: why.trim() }),
      },
      { via: "click" },
    );
    setBusy(false);
    if (r.ok) onClose();
    else setError(reasonOf(r.error));
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Move to ${to.name}`}
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={busy}
            onClick={() => void press()}
          >
            Move
          </Button>
        </>
      }
    >
      {stagesTo.length > 0 && (
        <Select
          label="Stage"
          options={stagesTo.map((s) => ({ value: s.id, label: s.name }))}
          value={stage ?? stagesTo[0]!.id}
          onValueChange={setStage}
        />
      )}
      <Field label="Why" area value={why} onValueChange={setWhy} />
      {error && <p className="an-err">{error}</p>}
    </Dialog>
  );
}

/** Give to: someone the person may give work to. A stage rule that refuses them can be passed by a person. */
function useGive(t: TaskData) {
  return async function give(
    owner: string,
    setAnyway?: boolean,
  ): Promise<void> {
    const r = await run(
      "task.give",
      { task: t.id, owner, ...(setAnyway && { setAnyway }) },
      { via: "click" },
    );
    if (r.ok) return;
    // A stage rule refused this owner: a person may give it anyway (ui/app/task-api.ts taskReassign).
    failed(
      r,
      r.error?.startsWith("task_stage_rule")
        ? { label: "Give anyway", run: () => void give(owner, true) }
        : undefined,
    );
  };
}

/** Agents first, then people; the one who has it is marked. */
export function ActorItems({
  current,
  onPick,
}: {
  current: string | null | undefined;
  onPick: (id: string) => void;
}) {
  const actors = useIdentities()?.actors ?? [];
  const agents = actors.filter((a) => a.kind === "agent");
  const people = actors.filter((a) => a.kind === "person");
  const item = (a: (typeof actors)[number]) => (
    <MenuItem
      key={a.id}
      label={a.name}
      lead={
        <Avatar decorative kind={a.kind} name={a.name} hue={a.hue} size={16} />
      }
      on={a.id === current}
      onSelect={() => onPick(a.id)}
    />
  );
  return (
    <>
      {agents.map(item)}
      {agents.length > 0 && people.length > 0 && <MenuRule />}
      {people.map(item)}
    </>
  );
}

/** Who has it, as a menu on any trigger: the face in the head, the line in Details. */
export function OwnerMenu({
  t,
  trigger,
}: {
  t: TaskData;
  trigger: ReactElement;
}) {
  const give = useGive(t);
  return (
    <Menu trigger={trigger}>
      <ActorItems current={t.owner_id} onPick={(id) => void give(id)} />
    </Menu>
  );
}

type Asking = "move" | "reopen" | "delete" | "rules" | null;

/** "⋯": snooze, done, close (the due date and tags edit in Details). Then the rest:
    watch the agent's session, copy the link, move to another pipeline, reopen with a reason, delete. Reopen and Delete
    ask first. */
export function MoreMenu({
  t,
  details = false,
}: {
  t: TaskData;
  details?: boolean;
}) {
  const [asking, setAsking] = useState<Asking>(null);
  const [to, setTo] = useState<{ pipeline: string; name: string } | null>(
    null,
  );
  const navigate = useNavigate();
  const owner = useActorIdentity(t.owner_id);
  const me = useQuery(meQuery).data?.id;
  const pipelines = useQuery(pipelinesQuery).data ?? [];
  const others = pipelines.filter((p) => p.id !== t.pipeline_id);
  const mayDelete = t.mover || (!!me && t.requester_id === me);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const open = (what: Exclude<Asking, null>) => {
    setError("");
    setAsking(what);
  };
  const press = async (id: string, input: object) => {
    setBusy(true);
    const r = await run(id, { task: t.id, ...input }, { via: "click" });
    setBusy(false);
    if (r.ok) setAsking(null);
    else setError(r.why ?? reasonOf(r.error)); // the server's own reason (it has work, who may) over "Not saved"
  };
  /** Close it as it stands, with Undo: Mark done says the work is finished, Close that it ends without it. */
  const closeIt = async () => {
    const r = await run("task.move", { task: t.id, to: "closed" }, { via: "click" });
    if (!r.ok) return failed(r);
    toast({
      text: "Closed",
      action: {
        label: "Undo",
        run: () =>
          void run("task.move", { task: t.id, to: "reopen", why: "Undid the close", undo: true }, { via: "click" }).then(
            (u) => (u.ok ? undefined : failed(u)),
          ),
      },
    });
  };
  const snooze = async (until: string | null) => {
    const r = await run("task.snooze", { task: t.id, until }, { via: "click" });
    if (!r.ok) failed(r);
  };
  const close = () => setAsking(null);
  const copyLink = async () => {
    const ok = await copyText(`${location.origin}/task/${t.number ?? t.id}`);
    toast(ok ? { text: "Link copied" } : { text: "Couldn’t copy the link", kind: "failed" });
  };
  const moveTo = (pipeline: string, name: string) => {
    open("move");
    setTo({ pipeline, name });
  };
  const cancel = <Button onClick={close}>Cancel</Button>;

  return (
    <>
      <PageMore>
        {details && (
          <>
            <MenuItem
              label="Details"
              icon="list"
              onSelect={() => {
                void navigate({ to: tabAddress(t, DETAILS) as never });
              }}
            />
            <MenuRule />
          </>
        )}
        {t.status === "open" && (
          <>
            {t.snoozed ? (
              <MenuItem
                label="Unsnooze"
                icon="clock"
                onSelect={() => void snooze(null)}
              />
            ) : (
              <MenuSub label="Snooze" icon="clock">
                {snoozeChoices().map(([label, at]) => (
                  <MenuItem
                    key={label}
                    label={label}
                    onSelect={() => void snooze(at.toISOString())}
                  />
                ))}
              </MenuSub>
            )}
            {supportsNotifyDone(t) && (
              <MenuItem
                label="Notify me when done"
                icon={t.notify_done ? "bellon" : "bell"}
                on={!!t.notify_done}
                onSelect={() => void toggleNotifyDone(t)}
              />
            )}
            <MenuRule />
            <MenuItem
              label="Mark done"
              icon="check"
              onSelect={() =>
                void run("task.done", { task: t.id }, { via: "click" }).then(
                  (r) => (r.ok ? undefined : failed(r)),
                )
              }
            />
            <MenuItem label="Close" icon="archive" onSelect={() => void closeIt()} />
          </>
        )}
        <MenuRule />
        {owner?.kind === "agent" && t.status === "open" && (
          <MenuItem
            label="Watch session"
            icon="computer"
            onSelect={() =>
              void navigate({
                to: whoHref(owner) as never,
                search: { tab: "screen" } as never,
              })
            }
          />
        )}
        <MenuItem
          label="Rules on this task"
          icon="rules"
          onSelect={() => open("rules")}
        />
        <MenuItem
          label="Copy link"
          icon="link"
          onSelect={() => void copyLink()}
        />
        {others.length > 0 && (
          <MenuSub label="Move to" icon="tasks">
            {others.map((p) => (
              <MenuItem
                key={p.id}
                label={p.name}
                onSelect={() => moveTo(p.id, p.name)}
              />
            ))}
          </MenuSub>
        )}
        {t.status !== "open" && (
          <MenuItem
            label="Reopen"
            icon="refresh"
            onSelect={() => open("reopen")}
          />
        )}
        {mayDelete && (
          <>
            <MenuRule />
            <MenuItem
              label="Delete"
              icon="close"
              onSelect={() => open("delete")}
            />
          </>
        )}
      </PageMore>

      {asking === "move" && to && (
        <MoveToPipeline t={t} to={to} onClose={close} />
      )}

      {asking === "reopen" && <ReopenAsk t={t} onClose={close} />}

      {asking === "rules" && <TaskRulesPanel t={t} onClose={close} />}

      <Dialog
        open={asking === "delete"}
        alert
        onOpenChange={(o) => !o && close()}
        title={`Delete “${t.title}”?`}
        actions={
          <>
            {cancel}
            <Button
              variant="primary"
              busy={busy}
              disabled={busy}
              onClick={() => press("task.delete", {})}
            >
              Delete
            </Button>
          </>
        }
      >
        {error && <p className="an-err">{error}</p>}
      </Dialog>
    </>
  );
}

/** Snooze's choices: the start of that day, local time (ui/app/task-props.ts snoozeItems). */
export function snoozeChoices(now = new Date()): [string, Date][] {
  const day = (n: number) => {
    const at = new Date(now);
    at.setHours(0, 0, 0, 0);
    at.setDate(at.getDate() + n);
    return at;
  };
  const monday = (8 - now.getDay()) % 7 || 7;
  return [
    ["Tomorrow", day(1)],
    ["Next week", day(monday)],
    ["In two weeks", day(14)],
    ["In a month", day(30)],
  ];
}

/** "bug, checkout" to its tags, once each. */
export const tagsOf = (text: string): string[] => [
  ...new Set(
    text
      .split(",")
      .map((x) => x.trim())
      .filter(Boolean),
  ),
];
