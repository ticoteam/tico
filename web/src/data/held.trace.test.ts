import { afterEach, expect, it } from "vitest";
import { clearHeld, connectionChanged, heldCount, hold } from "./held";

// The held queue, driven through every step formal/HeldWrites.tla names, with one observation per step in the model's
// words. With VITE_HELD_TRACE=1 (Vite passes only VITE_ names to the code) each observation is printed as one `HELD_TRACE {json}` line; scripts/check_formal.py
// collects them as JSON Lines and checks the run is a behaviour of the model (`everystate conform`): the model and
// this file change together, or the check fails.

type Write = "w1" | "w2" | "w3";
type Outcome = "none" | "pending" | "resolved" | "rejected";

const outcome: Record<Write, Outcome> = { w1: "none", w2: "none", w3: "none" };
const sent = new Set<Write>();
const replies: Partial<
  Record<Write, { ok: (v: unknown) => void; fail: (e: unknown) => void }>
> = {};
const lines: object[] = [];

function observe(action: string | null, params?: Write[]): void {
  const line = {
    ...(action && { action }),
    ...(params && { params }),
    state: {
      outcome: { ...outcome },
      sent: [...sent].sort(),
      held: heldCount(),
    },
  };
  lines.push(line);
}

function held(w: Write): void {
  outcome[w] = "pending";
  void hold(() => {
    sent.add(w);
    return new Promise((ok, fail) => (replies[w] = { ok, fail }));
  }).then(
    () => void (outcome[w] = "resolved"),
    () => void (outcome[w] = "rejected"),
  );
}

// The flush awaits each send and the caller's promise settles a few turns later; nothing here waits on a clock.
async function settled(): Promise<void> {
  for (let i = 0; i < 10; i++) await Promise.resolve();
}

afterEach(() => clearHeld());

it("records a run of the held queue that the HeldWrites model allows", async () => {
  observe(null);
  held("w1");
  observe("Hold", ["w1"]);
  held("w2");
  observe("Hold", ["w2"]);

  connectionChanged("live");
  observe("StartFlush");
  expect([...sent]).toEqual(["w1"]);

  replies.w1?.fail(new TypeError("Failed to fetch"));
  await settled();
  observe("SendNetFail");
  expect(heldCount()).toBe(2);

  connectionChanged("live");
  observe("StartFlush");

  replies.w1?.ok({ id: "m1" });
  await settled();
  observe("SendOk");
  expect(outcome.w1).toBe("resolved");
  expect([...sent].sort()).toEqual(["w1", "w2"]);

  replies.w2?.fail(Object.assign(new Error("Refused"), { status: 409 }));
  await settled();
  observe("SendRefused");
  expect(outcome.w2).toBe("rejected");
  expect(heldCount()).toBe(0);

  held("w3");
  observe("Hold", ["w3"]);
  clearHeld();
  await settled();
  observe("ClearHeld");
  expect(outcome.w3).toBe("rejected");

  if (import.meta.env.VITE_HELD_TRACE === "1")
    for (const line of lines)
      console.info(`HELD_TRACE ${JSON.stringify(line)}`);
  expect(lines).toHaveLength(10);
});
