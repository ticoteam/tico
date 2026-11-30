import { afterEach, expect, it } from "vitest";
import { clearHeld, connectionChanged, heldCount, hold } from "./held";

// The held queue, driven through the steps formal/HeldWrites.tla names, with one observation per step in the model's
// words. With VITE_HELD_TRACE=1 (Vite passes only VITE_ names to the code) each observation is printed as one
// `HELD_TRACE <run> {json}` line; scripts/check_formal.py collects each run as JSON Lines and checks it against the
// model (`everystate conform`): the model and this file change together, or the check fails.

type Write = "w1" | "w2" | "w3";
type Outcome = "none" | "pending" | "resolved" | "rejected";

function recorder(run: string) {
  const outcome: Record<Write, Outcome> = {
    w1: "none",
    w2: "none",
    w3: "none",
  };
  const sent = new Set<Write>();
  const replies: Partial<
    Record<Write, { ok: (v: unknown) => void; fail: (e: unknown) => void }>
  > = {};
  const lines: object[] = [];
  return {
    outcome,
    sent,
    replies,
    lines,
    observe(action: string | null, params?: Write[]): void {
      lines.push({
        ...(action && { action }),
        ...(params && { params }),
        state: {
          outcome: { ...outcome },
          sent: [...sent].sort(),
          held: heldCount(),
        },
      });
    },
    held(w: Write): void {
      outcome[w] = "pending";
      void hold(() => {
        sent.add(w);
        return new Promise((ok, fail) => (replies[w] = { ok, fail }));
      }).then(
        () => void (outcome[w] = "resolved"),
        () => void (outcome[w] = "rejected"),
      );
    },
    print(): void {
      if (import.meta.env.VITE_HELD_TRACE === "1")
        for (const line of lines)
          console.info(`HELD_TRACE ${run} ${JSON.stringify(line)}`);
    },
  };
}

// The flush awaits each send and the caller's promise settles a few turns later; nothing here waits on a clock.
async function settled(): Promise<void> {
  for (let i = 0; i < 10; i++) await Promise.resolve();
}

afterEach(() => clearHeld());

it("records a run of the held queue that the HeldWrites model allows", async () => {
  const t = recorder("queue");
  t.observe(null);
  t.held("w1");
  t.observe("Hold", ["w1"]);
  t.held("w2");
  t.observe("Hold", ["w2"]);

  connectionChanged("live");
  t.observe("StartFlush");
  expect([...t.sent]).toEqual(["w1"]);

  t.replies.w1?.fail(new TypeError("Failed to fetch"));
  await settled();
  t.observe("SendNetFail");
  expect(heldCount()).toBe(2);

  connectionChanged("live");
  t.observe("StartFlush");

  t.replies.w1?.ok({ id: "m1" });
  await settled();
  t.observe("SendOk");
  expect(t.outcome.w1).toBe("resolved");
  expect([...t.sent].sort()).toEqual(["w1", "w2"]);

  t.replies.w2?.fail(Object.assign(new Error("Refused"), { status: 409 }));
  await settled();
  t.observe("SendRefused");
  expect(t.outcome.w2).toBe("rejected");
  expect(heldCount()).toBe(0);

  t.held("w3");
  t.observe("Hold", ["w3"]);
  clearHeld();
  await settled();
  t.observe("ClearHeld");
  expect(t.outcome.w3).toBe("rejected");

  t.print();
  expect(t.lines).toHaveLength(10);
});

// The race the model found: a sign-out while a send is out, a new write held, then the old send answers. The queue
// must keep the new write and send it on the next return to live. Nothing is asserted about what the queue does here:
// scripts/check_formal.py compares the run with the model, and says whether held.ts drops the write again.
it("records the held queue through a sign-out while a send is in flight", async () => {
  const t = recorder("clear-during-flush");
  t.observe(null);
  t.held("w1");
  t.observe("Hold", ["w1"]);
  connectionChanged("live");
  t.observe("StartFlush");

  clearHeld();
  await settled();
  t.observe("ClearHeld");
  t.held("w2");
  t.observe("Hold", ["w2"]);

  t.replies.w1?.ok({ id: "m1" });
  await settled();
  t.observe("SendOk");

  connectionChanged("live");
  t.observe("StartFlush");
  t.replies.w2?.ok({ id: "m2" });
  await settled();
  t.observe("SendOk");

  t.print();
  expect(t.lines).toHaveLength(8);
});
