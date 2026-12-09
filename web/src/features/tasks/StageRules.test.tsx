import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRouteWithContext,
  createRouter,
  RouterProvider,
  useRouterState,
} from "@tanstack/react-router";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { ActionsRoot } from "@/actions";
import { keys, queryClient } from "@/data";
import { Toasts } from "@/kit/Toast";
import type { StageRule } from "@/features/routines/exports";
import {
  flowCountQuery,
  listParams,
  pipelinesQuery,
  type Pipeline,
  type TaskItem,
} from "./queries";
import { TasksPage } from "./TasksPage";

/* A stage's ⋯ → Rules: every rule acting on the stage beside the board, read by everyone, changed by whoever may change
   the board (task "Edit stage rules from the stage's ... menu"). */

vi.mock("@/tico/dot", () => ({
  Dot: () => <span className="dot" />,
  dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null },
}));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
function serve(
  reply: (url: string, method: string, body: unknown) => Reply | undefined,
) {
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string" ? JSON.parse(init.body) : init?.body;
    if (method !== "GET") sent.push({ url: String(url), method, body });
    const r = reply(String(url), method, body) ?? { status: 200, body: {} };
    return new Response(JSON.stringify(r.body), {
      status: r.status,
      headers: { "Content-Type": "application/json" },
    });
  });
}

/** The board as its route draws it: with the address's search, so a panel the page opens shows. */
function Board() {
  const search = useRouterState({ select: (r) => r.location.search }) as Record<
    string,
    string
  >;
  return <TasksPage pipeline="eng" search={search} />;
}

function show(node: ReactNode, at: string) {
  const routeTree = createRootRouteWithContext<{
    queryClient: typeof queryClient;
  }>()({
    component: function TestShell() {
      return (
        <>
          <ActionsRoot dot={() => null} fold={() => undefined} />
          {node}
        </>
      );
    },
  });
  const router = createRouter({
    routeTree,
    context: { queryClient },
    history: createMemoryHistory({ initialEntries: [at] }),
  });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

const PIPE: Pipeline = {
  id: "eng",
  name: "Engineering",
  stages: [
    { id: "s1", name: "Spec" },
    { id: "s2", name: "Build" },
  ],
  owner: null,
  done: { id: "sd", name: "Done" },
  closed: { id: "sc", name: "Closed" },
  mayChange: true,
  manager: "human:dana",
};
const REC = {
  id: "eng",
  name: "Engineering",
  goal: "",
  prefix: null,
  manager_id: "human:dana",
  settings_version: 3,
  done: null,
  closed: null,
  stages: [
    {
      id: "s1",
      name: "Spec",
      side: false,
      purpose: "",
      owner: null,
      requirements: [
        { id: "q1", kind: "page", settings: { document: "the spec" } },
      ],
    },
    {
      id: "s2",
      name: "Build",
      side: false,
      purpose: "",
      owner: null,
      requirements: [],
    },
  ],
};

const rule = (over: Partial<StageRule>): StageRule => ({
  id: "r",
  name: "",
  pipeline_id: "eng",
  pipeline_name: "Engineering",
  stages: ["s1"],
  stage_names: ["Spec"],
  scope: "stage",
  event: "timer",
  timer: { kind: "in_stage", hours: 48 },
  cond: {},
  jev: null,
  then: "mark_late",
  status: "active",
  revision: 1,
  can_edit: true,
  ...over,
});
const LATE = rule({ id: "late", name: "Late" });
const SNOOZE = rule({
  id: "snz",
  name: "Snooze only for a real wait",
  pipeline_id: "",
  pipeline_name: "",
  stages: [],
  stage_names: [],
  scope: "company",
  event: "bot_snoozes",
  timer: null,
  jev: "Is it a real wait?",
  then: "block",
  can_edit: false,
});
const QUIET = rule({
  id: "quiet",
  name: "Quiet bot tasks",
  stages: [],
  stage_names: [],
  scope: "pipeline",
  timer: { kind: "quiet", hours: 6 },
  then: "tell_manager",
});
const OWNER = rule({
  id: "own",
  name: "Owner on the team",
  event: "enters",
  timer: null,
  then: "block",
});
// None of these act on Spec: another stage's, another pipeline's, and one task's own.
const ELSEWHERE = [
  rule({
    id: "b1",
    name: "Build only",
    stages: ["s2"],
    stage_names: ["Build"],
  }),
  rule({ id: "x1", name: "Other board", pipeline_id: "ops", stages: [] }),
  rule({ id: "t1", name: "One task", target_id: "task-9" }),
];

let live: StageRule[] = [];
const answer = (
  url: string,
  method: string,
  body: unknown,
): Reply | undefined => {
  if (url.startsWith("/api/v2/stage-rules") && method === "GET")
    return { status: 200, body: { items: live, built_in: [], may_add: true } };
  if (url === "/api/v2/pipelines/eng" && method === "GET")
    return { status: 200, body: { pipeline: REC } };
  if (url === "/api/v2/stage-rules" && method === "POST") {
    const made = rule({
      ...(body as Partial<StageRule>),
      id: "new1",
      pipeline_id: "eng",
      stage_names: ["Spec"],
    });
    live = [...live, made];
    return { status: 200, body: made };
  }
  if (/\/api\/v2\/stage-rules\/[^/]+$/.test(url) && method === "POST") {
    const id = url.split("/").at(-1)!;
    live = live.map((r) =>
      r.id === id
        ? { ...r, ...(body as Partial<StageRule>), revision: r.revision + 1 }
        : r,
    );
    return { status: 200, body: live.find((r) => r.id === id) };
  }
  if (url.endsWith("/retire") && method === "POST") {
    const id = url.split("/").at(-2)!;
    live = live.filter((r) => r.id !== id);
    return { status: 200, body: {} };
  }
  if (url.startsWith("/api/v2/monitors?on=stage")) {
    // Edit stage's own timers: Spec's own timer rules, as the monitors listing gives them.
    const monitors = live
      .filter(
        (r) => !r.target_id && r.stages.includes("s1") && r.event === "timer",
      )
      .map((r) => ({
        ...r,
        target_id: "",
        ask: "",
        do: "wake_owner",
        reason: "",
        cost: "free",
        on_kind: "stage",
      }));
    return {
      status: 200,
      body: {
        on: "stage:s1",
        groups: [{ level: "stage", monitors }],
        truncated: false,
      },
    };
  }
  return undefined;
};

const seed = (p: Partial<Pipeline>, tasks: TaskItem[] = []) => {
  queryClient.setQueryData(pipelinesQuery.queryKey, [{ ...PIPE, ...p }]);
  queryClient.setQueryData(keys.tasks.list(listParams("eng", {})), {
    tasks,
    cursor: null,
  });
  queryClient.setQueryData(["flow"], { count: 0, items: [] });
};

const openStageMenu = async (stage = "Spec") => {
  fireEvent.click(
    await screen.findByRole("button", { name: `More, ${stage}` }),
  );
};

beforeAll(() =>
  queryClient.setDefaultOptions({
    queries: { ...queryClient.getDefaultOptions().queries, retry: false },
  }),
);
beforeEach(() => {
  sent = [];
  live = [LATE, SNOOZE, QUIET, OWNER, ...ELSEWHERE];
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(["me"], {
    id: "human:me",
    email: "",
    role: "person",
    slug: null,
  });
  const people = [{ id: "human:dana", kind: "person", name: "Dana Ito" }];
  queryClient.setQueryData(["directory"], {
    actors: people,
    byId: Object.fromEntries(people.map((a) => [a.id, a])),
  });
  queryClient.setQueryData(["tags"], []);
  queryClient.setQueryData(flowCountQuery.queryKey, { count: 0, wakeAt: null });
  serve(answer);
});
afterEach(() => vi.unstubAllGlobals());

describe("Stage rules inline in Edit stage", () => {
  it("stage ⋯ menu has Edit stage and no separate Rules item", async () => {
    seed({});
    const router = show(<Board />, "/tasks/eng");
    await openStageMenu();
    const edit = await screen.findByRole("menuitem", { name: "Edit stage" });
    expect(screen.queryByRole("menuitem", { name: /^Rules/ })).toBeNull();
    fireEvent.click(edit);
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ panel: "stage:s1" }),
    );
  });

  it("shows matching rules in Edit stage, tags reach and cost, locks company rules, and excludes unrelated rules", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=stage%3As1");
    const arrive = await screen.findByRole("region", {
      name: "When a task arrives",
    });
    const stuck = screen.getByRole("region", { name: "When stuck" });

    expect(await within(arrive).findByText("Owner on the team")).toBeTruthy();
    const quiet = (await within(stuck).findByText("Quiet bot tasks")).closest(
      ".sp-ln",
    ) as HTMLElement;
    expect(quiet.textContent).toContain("every stage of Engineering");
    expect(quiet.textContent).toContain("free");
    const snooze = within(stuck)
      .getByText("Snooze only for a real wait")
      .closest(".sp-ln") as HTMLElement;
    expect(snooze.textContent).toContain("company");
    expect(snooze.textContent).toContain("1 call");
    expect(
      within(snooze).getByRole("img", {
        name: "Snooze only for a real wait is locked",
      }),
    ).toBeTruthy();
    expect(within(snooze).queryByRole("button", { name: /^Edit / })).toBeNull();

    for (const r of ELSEWHERE) expect(screen.queryByText(r.name)).toBeNull();
  });

  it("hides Edit and Remove on stage rules when the reader may not change the board", async () => {
    seed({ mayChange: false });
    show(<Board />, "/tasks/eng?panel=stage%3As1");
    await screen.findByText("Owner on the team");
    const arrive = screen.getByRole("region", { name: "When a task arrives" });
    const stuck = screen.getByRole("region", { name: "When stuck" });
    expect(within(arrive).queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(
      within(arrive).queryByRole("button", { name: /^Remove / }),
    ).toBeNull();
    expect(within(stuck).queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(
      within(stuck).queryByRole("button", { name: /^Remove / }),
    ).toBeNull();
  });

  it("edits a wide rule inline inside Edit stage only once its reach is confirmed; Cancel sends nothing", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=stage%3As1");
    await screen.findByText("Quiet bot tasks");
    fireEvent.click(
      screen.getByRole("button", { name: "Edit Quiet bot tasks" }),
    );
    expect(
      await screen.findByText("This changes the rule on 2 stages."),
    ).toBeTruthy();
    fireEvent.change(screen.getByRole("spinbutton", { name: "Hours" }), {
      target: { value: "12" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    let ask = await screen.findByRole("alertdialog", {
      name: "This changes the rule on 2 stages.",
    });
    fireEvent.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(sent.some((s) => s.url === "/api/v2/stage-rules/quiet")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    ask = await screen.findByRole("alertdialog", {
      name: "This changes the rule on 2 stages.",
    });
    fireEvent.click(within(ask).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(sent.some((s) => s.url === "/api/v2/stage-rules/quiet")).toBe(
        true,
      ),
    );
    expect(
      sent.find((s) => s.url === "/api/v2/stage-rules/quiet")!.body,
    ).toMatchObject({
      timer: { kind: "quiet", hours: 12 },
      revision: 1,
      stages: [],
    });
    // Back in Edit stage.
    expect(
      await screen.findByRole("region", { name: "When a task arrives" }),
    ).toBeTruthy();
  });

  it("asks before an inline edit moves this stage's own rule to another stage, and not when it stays", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=stage%3As1");
    await screen.findByText("Owner on the team");
    fireEvent.click(
      screen.getByRole("button", { name: "Edit Owner on the team" }),
    );
    fireEvent.click(await screen.findByRole("combobox", { name: "Stage" }));
    const build = await screen.findByRole("option", { name: "Build" });
    fireEvent.pointerDown(build, { pointerType: "mouse" });
    fireEvent.click(build);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const ask = await screen.findByRole("alertdialog", {
      name: "This moves the rule off Spec.",
    });
    fireEvent.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(sent.some((s) => s.url === "/api/v2/stage-rules/own")).toBe(false);
    // Back on Spec, Save sends at once.
    fireEvent.click(screen.getByRole("combobox", { name: "Stage" }));
    const spec = await screen.findByRole("option", { name: "Spec" });
    fireEvent.pointerDown(spec, { pointerType: "mouse" });
    fireEvent.click(spec);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(sent.some((s) => s.url === "/api/v2/stage-rules/own")).toBe(true),
    );
    expect(
      sent.find((s) => s.url === "/api/v2/stage-rules/own")!.body,
    ).toMatchObject({ stages: ["s1"] });
    expect(
      await screen.findByRole("region", { name: "When a task arrives" }),
    ).toBeTruthy();
  });

  it("removes a stage rule inline from Edit stage once confirmed, keeping Edit stage open", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=stage%3As1");
    await screen.findByText("Owner on the team");
    fireEvent.click(
      screen.getByRole("button", { name: "Remove Owner on the team" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(
        sent.some((s) => s.url === "/api/v2/stage-rules/own/retire"),
      ).toBe(true),
    );
    await waitFor(() => expect(screen.queryByText("Owner on the team")).toBeNull());
    expect(screen.getByText("Quiet bot tasks")).toBeTruthy();
  });
});
