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

const openRules = async (stage = "Spec") => {
  fireEvent.click(
    await screen.findByRole("button", { name: `More, ${stage}` }),
  );
  const item = await screen.findByRole("menuitem", { name: /^Rules/ });
  return item;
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

describe("A stage's Rules, from its ⋯", () => {
  it("a teammate who may not change the board finds Rules on an empty stage and reads every rule acting there, with no way to change one", async () => {
    seed({ mayChange: false });
    show(<Board />, "/tasks/eng");
    const item = await openRules();
    // Its count is every rule acting on Spec: Late, Snooze only for a real wait, Quiet bot tasks, Owner on the team.
    await waitFor(() => expect(item.textContent).toContain("4"));
    expect(screen.queryByRole("menuitem", { name: "Edit stage" })).toBeNull();
    fireEvent.click(item);

    const panel = (await screen.findByText("Rules · Spec")).closest(
      ".sp-pnl",
    ) as HTMLElement;
    const here = within(panel).getByRole("region", { name: "While here" });
    const entering = within(panel).getByRole("region", { name: "On entering" });
    await within(here).findByText("Late");
    expect(within(here).getByText("Snooze only for a real wait")).toBeTruthy();
    expect(within(here).getByText("Quiet bot tasks")).toBeTruthy();
    expect(within(entering).getByText("Owner on the team")).toBeTruthy();
    // To leave is read from the stage itself.
    expect(
      await within(
        within(panel).getByRole("region", { name: "To leave" }),
      ).findByText("Approve the spec"),
    ).toBeTruthy();
    // No rule of another stage, another board or one task.
    for (const r of ELSEWHERE)
      expect(within(panel).queryByText(r.name)).toBeNull();
    // Read-only: who can change it, and no Add, Edit or Remove.
    expect(
      within(panel).getByText(
        "Only Dana Ito (Manager) and Admins can change this board.",
      ),
    ).toBeTruthy();
    expect(
      within(panel).queryByRole("button", { name: /^Add rule/ }),
    ).toBeNull();
    expect(within(panel).queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(
      within(panel).queryByRole("button", { name: /^Remove / }),
    ).toBeNull();
  });

  it("tags how far a rule reaches and what it costs, and locks a company rule its reader may not change", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    const quiet = (await screen.findByText("Quiet bot tasks")).closest(
      ".sp-ln",
    ) as HTMLElement;
    expect(quiet.textContent).toContain("every stage of Engineering");
    expect(quiet.textContent).toContain("free");
    const snooze = screen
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
    // A rule of Spec's own says nothing of reach.
    const late = screen.getByText("Late").closest(".sp-ln") as HTMLElement;
    expect(late.textContent).not.toContain("stages");
  });

  it("adds a rule under While here with the board, the stage and a timer already chosen, and stays on the board", async () => {
    seed({});
    const router = show(<Board />, "/tasks/eng");
    fireEvent.click(await openRules());
    fireEvent.click(
      await screen.findByRole("button", { name: "Add rule, While here" }),
    );
    expect(
      (await screen.findByRole("combobox", { name: "Pipeline" })).textContent,
    ).toContain("Engineering");
    expect(
      screen.getByRole("combobox", { name: "Stage" }).textContent,
    ).toContain("Spec");
    expect(
      screen.getByRole("combobox", { name: "When" }).textContent,
    ).toContain("A timer");
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Stuck a week" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add rule" }));
    await waitFor(() =>
      expect(sent.some((s) => s.url === "/api/v2/stage-rules")).toBe(true),
    );
    expect(
      sent.find((s) => s.url === "/api/v2/stage-rules")!.body,
    ).toMatchObject({ pipeline: "eng", stages: ["s1"], event: "timer" });
    // Back on the stage's rules, the new one in it, and still on the board.
    expect(await screen.findByText("Stuck a week")).toBeTruthy();
    expect(router.state.location.pathname).not.toContain("rules");
    expect(router.state.location.search).toMatchObject({ panel: "rules:s1" });
  });

  it("edits a rule acting on every stage only once its reach is confirmed; Cancel sends nothing", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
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
    // Save asks first; Cancel leaves the rule as it was.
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
    expect(await screen.findByText("Quiet bot tasks")).toBeTruthy();
  });

  it("keeps every stage of a rule on several stages when only its hours change", async () => {
    live = [
      ...live,
      rule({
        id: "two",
        name: "Spec and Build",
        stages: ["s1", "s2"],
        stage_names: ["Spec", "Build"],
      }),
    ];
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    await screen.findByText("Spec and Build");
    fireEvent.click(
      screen.getByRole("button", { name: "Edit Spec and Build" }),
    );
    fireEvent.change(await screen.findByRole("spinbutton", { name: "Hours" }), {
      target: { value: "72" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    fireEvent.click(
      within(
        await screen.findByRole("alertdialog", {
          name: "This changes the rule on 2 stages.",
        }),
      ).getByRole("button", { name: "Save" }),
    );
    await waitFor(() =>
      expect(sent.some((s) => s.url === "/api/v2/stage-rules/two")).toBe(true),
    );
    expect(
      sent.find((s) => s.url === "/api/v2/stage-rules/two")!.body,
    ).toMatchObject({ stages: ["s1", "s2"], timer: { hours: 72 } });
  });

  it("asks before saving a rule on the whole board when the board's other stage is a side stage", async () => {
    // One main stage and one side stage: the rule acts on both, so its reach is 2.
    seed({
      stages: [
        { id: "s1", name: "Spec" },
        { id: "sx", name: "Parked", side: true },
      ],
    });
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    await screen.findByText("Quiet bot tasks");
    fireEvent.click(
      screen.getByRole("button", { name: "Edit Quiet bot tasks" }),
    );
    fireEvent.change(await screen.findByRole("spinbutton", { name: "Hours" }), {
      target: { value: "12" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByRole("alertdialog", {
        name: "This changes the rule on 2 stages.",
      }),
    ).toBeTruthy();
    expect(sent.some((s) => s.url === "/api/v2/stage-rules/quiet")).toBe(false);
  });

  it("asks before an edit moves this stage's own rule to another stage, and not when it stays", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    await screen.findByText("Late");
    fireEvent.click(screen.getByRole("button", { name: "Edit Late" }));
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
    expect(sent.some((s) => s.url === "/api/v2/stage-rules/late")).toBe(false);
    // Back on Spec, Save sends at once.
    fireEvent.click(screen.getByRole("combobox", { name: "Stage" }));
    const spec = await screen.findByRole("option", { name: "Spec" });
    fireEvent.pointerDown(spec, { pointerType: "mouse" });
    fireEvent.click(spec);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(sent.some((s) => s.url === "/api/v2/stage-rules/late")).toBe(true),
    );
    expect(
      sent.find((s) => s.url === "/api/v2/stage-rules/late")!.body,
    ).toMatchObject({ stages: ["s1"] });
  });

  it("removes a rule once it is confirmed, and keeps the panel open", async () => {
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    await screen.findByText("Late");
    fireEvent.click(screen.getByRole("button", { name: "Remove Late" }));
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(
        sent.some((s) => s.url === "/api/v2/stage-rules/late/retire"),
      ).toBe(true),
    );
    await waitFor(() => expect(screen.queryByText("Late")).toBeNull());
    expect(screen.getByText("Quiet bot tasks")).toBeTruthy();
  });

  it("Edit stage shows the same rules in the same groups as the stage's Rules, and opens them there", async () => {
    seed({});
    const targets = (el: HTMLElement) =>
      new Set(
        [...el.querySelectorAll('[data-target^="rule:"]')].map((x) =>
          x.getAttribute("data-target"),
        ),
      );
    const router = show(<Board />, "/tasks/eng?panel=rules%3As1");
    await screen.findByText("Late");
    const inPanel = {
      entering: targets(screen.getByRole("region", { name: "On entering" })),
      here: targets(screen.getByRole("region", { name: "While here" })),
    };
    expect(inPanel.entering.size).toBe(1);
    expect(inPanel.here.size).toBe(3);

    await router.navigate({ to: ".", search: { panel: "stage:s1" } as never });
    const arrive = await screen.findByRole("region", {
      name: "When a task arrives",
    });
    const stuck = screen.getByRole("region", { name: "When stuck" });
    await waitFor(() =>
      expect(within(stuck).getAllByText(/48/).length).toBeGreaterThan(0),
    );
    await waitFor(() => expect(targets(arrive)).toEqual(inPanel.entering));
    await waitFor(() => expect(targets(stuck)).toEqual(inPanel.here));

    fireEvent.click(
      within(arrive).getByRole("button", { name: "Edit Owner on the team" }),
    );
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ panel: "rules:s1" }),
    );
    expect(await screen.findByText("Rules · Spec")).toBeTruthy();
  });

  it("says the rules did not load rather than that there are none", async () => {
    serve((url, method, body) =>
      url.startsWith("/api/v2/stage-rules") && method === "GET"
        ? { status: 500, body: { error: { code: "internal", detail: "down" } } }
        : answer(url, method, body),
    );
    seed({});
    show(<Board />, "/tasks/eng?panel=rules%3As1");
    expect((await screen.findAllByText(/didn.t load/)).length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText("None yet")).toBeNull();
  });
});
