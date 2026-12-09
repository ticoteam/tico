import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useState, type ReactNode } from "react";
import { ApiError } from "@/api/client";
import { answerLine, jumpTo, RuleCheck } from "@/conversation";
import { queryClient } from "@/data";
import { useIdentities } from "@/data/directory";
import { pipelinesQuery } from "@/features/tasks/routing";
import { Ago } from "@/kit/Ago";
import { Button } from "@/kit/Button";
import { Dialog } from "@/kit/Dialog";
import { Empty } from "@/kit/Empty";
import { Field } from "@/kit/Field";
import { FlowMark } from "@/kit/FlowMark";
import { Icon } from "@/kit/Icon";
import { Link } from "@/kit/Link";
import { IconButton } from "@/kit/IconButton";
import { Facts, LabelValue } from "@/kit/LabelValue";
import { Menu } from "@/kit/Menu";
import { Row } from "@/kit/Row";
import { Segmented } from "@/kit/Segmented";
import { Select } from "@/kit/Select";
import { fmtDate } from "@/lib";
import { SidePanel } from "@/pagekinds";
import { ROUTINES, type RuleScope } from "./actions";
import { DuePanel } from "./DuePanel";
import {
  Face,
  PartyPick,
  press,
  RemoveItem,
  useConfirmRemove,
  useName,
  useNamer,
  Verb,
  Word,
} from "./parts";
import {
  orgRuleQuery,
  orgRulesQuery,
  partiesOf,
  placeMonitorsQuery,
  ruleBreaksQuery,
  ruleHistoryMore,
  ruleHistoryQuery,
  ruleSourcesQuery,
  saveMonitor,
  stageRulesQuery,
  teamsQuery,
  type RuleBreaks,
} from "./queries";
import type { RuleBreak } from "@/conversation";
import type { OrgRule, RuleHold, RuleVersion, StageRule } from "./types";
import {
  agentWords,
  BROKEN,
  cap,
  dayWords,
  exactWords,
  isSkipRule,
  STAGE_EVENTS,
  STAGE_THENS,
  STAGE_TIMERS,
  stageParts,
} from "./words";

/* One rule, as a panel (rules.js rulePanel): When, Check and Then as facts, then the tasks it holds. Edit turns the
   panel into the rule's editor; `org:new` and `stage:new` open the editor empty. */

export function RulePanel({
  panel,
  scope,
  onClose,
}: {
  panel: string;
  scope?: RuleScope;
  onClose: () => void;
}) {
  const [kind, id = ""] = panel.split(/:(.*)/s) as [
    "org" | "stage" | "due" | "rule",
    string?,
  ];
  if (kind === "due") return <DuePanel id={id} onClose={onClose} />;
  if (kind === "rule" && id === "new")
    return (
      <NewRulePanel initialScope={scope} onDone={onClose} onClose={onClose} />
    );
  if (kind === "stage")
    return id === "new" ? (
      <StageEditor onDone={onClose} onClose={onClose} />
    ) : (
      <StageView id={id} onClose={onClose} />
    );
  if (id === "new")
    return (
      <OrgEditor
        outside={scope === "external"}
        onDone={onClose}
        onClose={onClose}
      />
    );
  return <OrgView id={id} onClose={onClose} />;
}

function Gone({
  title,
  loading,
  onClose,
}: {
  title: string;
  loading: boolean;
  onClose: () => void;
}) {
  return (
    <SidePanel className="rr" title={title} onClose={onClose}>
      {!loading && <Empty icon="alert" title="This rule is gone" />}
    </SidePanel>
  );
}

function Head({
  onEdit,
  onRemove,
  can,
  tmp,
}: {
  onEdit: () => void;
  onRemove: () => void;
  can: boolean;
  tmp: boolean;
}) {
  if (!can) return null;
  return (
    <>
      <IconButton
        icon="edit"
        label="Edit"
        quiet
        disabled={tmp}
        onClick={onEdit}
      />
      <Menu
        trigger={<IconButton icon="more" label="More" quiet disabled={tmp} />}
      >
        <RemoveItem onSelect={onRemove} />
      </Menu>
    </>
  );
}

// ---------------------------------------------------------------- a company rule

const brokenWords = (r: Pick<OrgRule, "if_broken">) =>
  BROKEN.find((b) => b.value === (r.if_broken ?? "block"))?.label ?? "Block";

const whereLabel = (terms: readonly string[] | null | undefined): string => {
  if (!terms?.length) return "";
  return terms
    .map((t) => INTERNAL_WHENS.find((w) => w.value === t)?.label ?? t)
    .join(", ");
};

function OrgView({ id, onClose }: { id: string; onClose: () => void }) {
  const active = useQuery(orgRulesQuery("active"));
  const suggested = useQuery(orgRulesQuery("suggested"));
  const fromList =
    active.data?.find((x) => x.id === id) ??
    suggested.data?.find((x) => x.id === id);
  const one = useQuery({
    ...orgRuleQuery(id),
    enabled: !fromList && !id.startsWith("tmp:"),
  });
  const r = fromList ?? one.data;
  const [editing, setEditing] = useState(false);
  const remove = useConfirmRemove();
  const name = useNamer();
  const reviewer = useName(r?.reviewer ? `human:${r.reviewer.id}` : null);
  if (!r)
    return (
      <Gone
        title="Rule"
        loading={active.isPending || one.isPending}
        onClose={onClose}
      />
    );
  if (editing)
    return (
      <OrgEditor
        rule={r}
        outside={r.kind === "external"}
        onDone={() => setEditing(false)}
        onClose={onClose}
      />
    );
  const tmp = r.id.startsWith("tmp:");
  const quote = r.cite && !r.cite.hidden && r.cite.quote ? r.cite : null;
  const dues = r.due ?? [];
  const whenText = whereLabel(r.where);
  return (
    <SidePanel
      className="rr"
      title={r.kind === "external" ? "Outside rule" : "Rule"}
      target={`rule:${r.id}`}
      onClose={onClose}
      actions={
        <Head
          can={r.can_edit}
          tmp={tmp}
          onEdit={() => setEditing(true)}
          onRemove={() =>
            remove.confirm(
              "this rule",
              () => void press("rules.remove", { rule: r.id, kind: "org" }),
            )
          }
        />
      }
    >
      <section className="rail-sec">
        <p className="inst t-read">{agentWords(r.text)}</p>
        <Facts label="About">
          {whenText && <LabelValue label="When">{whenText}</LabelValue>}
          <LabelValue label="If broken">
            {r.if_broken === "escalate"
              ? `Ask ${reviewer || r.reviewer?.name || "the manager"}`
              : brokenWords(r)}
          </LabelValue>
          <LabelValue label="Who">
            {partiesOf(r.who).map(name).join(", ")}
          </LabelValue>
          {r.source?.name && (
            <LabelValue label="From">{r.source.name}</LabelValue>
          )}
          {r.updated_at && (
            <LabelValue label="Changed">{fmtDate(r.updated_at)}</LabelValue>
          )}
        </Facts>
        {quote && (
          <blockquote className="rr-quote t-read">
            {quote.file_id ? (
              <Link
                className="verb"
                href={`/library/files?file=${encodeURIComponent(quote.file_id)}`}
              >
                {quote.section || "Document"}
              </Link>
            ) : (
              <b>{quote.section || "Document"}</b>
            )}{" "}
            “{quote.quote}”
          </blockquote>
        )}
      </section>
      {r.exact_check && (
        <section className="rail-sec">
          <h3>Checked exactly</h3>
          <p className="inst t-read">{exactWords(r.exact_check)}</p>
        </section>
      )}
      {(dues.length > 0 || (r.can_edit && !tmp)) && (
        <section className="rail-sec">
          <h3>
            Due
            {r.can_edit && !tmp && (
              <Verb
                onClick={() => void press("rules.newDue", { rule: r.id })}
                target={`due-new:${r.id}`}
              >
                Add date
              </Verb>
            )}
          </h3>
          {dues.map((d) => (
            <Row
              key={d.id}
              className="prun"
              title={dueWords(d)}
              href={`${ROUTINES}?panel=${encodeURIComponent(`due:${d.id}`)}`}
              target={`due:${d.id}`}
            >
              <span className="run-at">{dayWords(d.due_on)}</span>
              <span className="row-sub">{dueWords(d)}</span>
              {d.status === "overdue" ? (
                <Word>Overdue</Word>
              ) : (
                <span className="row-age" />
              )}
            </Row>
          ))}
          {!!r.due_more && <p className="row-sub">{`${r.due_more} more`}</p>}
        </section>
      )}
      {!tmp && r.if_broken === "warn" && r.can_edit && <Breaks id={r.id} />}
      {!tmp && <History id={r.id} />}
      {remove.node}
    </SidePanel>
  );
}

const count = (n: number, one: string, many: string) =>
  `${n} ${n === 1 ? one : many}`;

/** Where a break's message is: its task, else its chat; nowhere for a reader who may not read it now. */
const breakHref = (b: {
  task_id: string | null;
  conversation_id: string | null;
}) =>
  b.task_id
    ? `/task/${encodeURIComponent(b.task_id)}`
    : b.conversation_id
      ? `/threads/${encodeURIComponent(b.conversation_id)}`
      : undefined;

/** Its chat, once open, goes to the message itself, paging back to an older one (Outline jumpTo waits for the chat). */
const toMessage = (b: RuleBreak) => () => {
  if (b.conversation_id && b.message_id)
    jumpTo(b.conversation_id, b.message_id);
};

/** An Ask rule's breaks of the last 30 days and their tally (Spec "Rule warning asks Block or Don't block", AC 6, 7):
    the date, the bot, the message's first line going to it, the answer, who gave it and the note. An open one has the
    same two buttons as on the message, for its Admins and editors (`may_answer`), and is acted on the same way. */
function Breaks({ id }: { id: string }) {
  const q = useQuery(ruleBreaksQuery(id));
  if (!q.data) return null;
  const { tally, breaks } = q.data;
  const keep = (b: RuleBreak) =>
    queryClient.setQueryData<RuleBreaks>(
      ruleBreaksQuery(id).queryKey,
      (d) =>
        d && { ...d, breaks: d.breaks.map((x) => (x.id === b.id ? b : x)) },
    );
  return (
    <section className="rail-sec rr-breaks-sec" aria-label="Breaks">
      <h3>Breaks</h3>
      <p className="row-sub">
        {`Last 30 days: ${count(tally.breaks, "break", "breaks")} \u00b7 ${tally.block} Yes, block \u00b7 ${tally.pass} Don't block \u00b7 ${tally.open} not answered`}
      </p>
      {breaks.length > 0 && (
        <ul className="rr-breaks">
          {breaks.map((b) => {
            const to = breakHref(b);
            return (
              <li
                key={b.id}
                className="rr-break"
                data-target={`rule-break:${b.id}`}
              >
                <div className="rr-break-head">
                  <span className="row-sub">{`${fmtDate(b.created_at)} \u00b7 ${b.bot_name}`}</span>
                  {to && b.first_line ? (
                    <Link className="verb" href={to} onClick={toMessage(b)}>
                      {b.first_line}
                    </Link>
                  ) : (
                    <span className="row-sub">A message you can't read</span>
                  )}
                </div>
                {b.answer ? (
                  <>
                    <p className="row-sub">{answerLine(b)}</p>
                    {b.note && <p className="row-sub">{`Note: ${b.note}`}</p>}
                  </>
                ) : b.may_answer ? (
                  <RuleCheck b={b} onChange={keep} />
                ) : (
                  <p className="row-sub">Not answered</p>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

const DUE_REPEATS: Record<string, string> = {
  weekly: "Every week",
  monthly: "Every month",
  quarterly: "Every quarter",
  yearly: "Every year",
};
const dueWords = (d: { repeats?: string; task_days?: number | null }) =>
  [
    DUE_REPEATS[d.repeats ?? ""] ?? "Once",
    d.task_days != null ? `task ${d.task_days} days before` : "",
  ]
    .filter(Boolean)
    .join(", ");

const MANAGER = "manager";
const NEW_FROM = "+new";
const FROM_KINDS = [
  { value: "vendor", label: "Vendor" },
  { value: "customer", label: "Customer" },
  { value: "government", label: "Government" },
  { value: "other", label: "Other" },
] as const;
type FromKind = (typeof FROM_KINDS)[number]["value"];

const NEW_RULE_SCOPES = [
  { value: "internal", label: "Internal" },
  { value: "external", label: "External" },
  { value: "pipelines", label: "Pipeline" },
  { value: "agents", label: "Agent" },
  { value: "system", label: "System" },
] as const;
type NewRuleScope = (typeof NEW_RULE_SCOPES)[number]["value"];

/** Common scopes from the company rules API. */
const INTERNAL_WHENS = [
  { value: "anywhere", label: "Every message or action" },
  { value: "kind:ask", label: "Before asking a person" },
  { value: "kind:dm", label: "In direct chats" },
  { value: "has_outside_members", label: "With outside members" },
] as const;
/** Unified + Add rule panel supporting Internal, External, Pipeline/Stage, Agent, and System. */
function NewRulePanel({
  initialScope,
  onDone,
  onClose,
}: {
  initialScope?: RuleScope;
  onDone: () => void;
  onClose: () => void;
}) {
  const defaultScope: NewRuleScope =
    initialScope === "external" ||
    initialScope === "pipelines" ||
    initialScope === "agents" ||
    initialScope === "system"
      ? initialScope
      : "internal";
  const [scope, setScope] = useState<NewRuleScope>(defaultScope);
  const navigate = useNavigate();
  const actors = useIdentities()?.actors ?? [];
  const agents = actors.filter((a) => a.kind === "agent");
  const [agentSlug, setAgentSlug] = useState<string>(
    agents[0]?.slug ?? agents[0]?.id.replace(/^bot:/, "") ?? "",
  );
  const health = useQuery({
    ...placeMonitorsQuery("system:health"),
    enabled: scope === "system",
  });
  const healthRule = health.data?.groups[0]?.monitors[0];
  const [healthDraft, setHealthDraft] = useState<{
    revision: number;
    ask: string;
  } | null>(null);
  const [healthConflict, setHealthConflict] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const scopePick = (
    <div className="rr-field">
      <span className="set-name">Where</span>
      <Segmented
        label="Where"
        options={NEW_RULE_SCOPES}
        value={scope}
        onValueChange={setScope}
      />
    </div>
  );

  if (scope === "internal" || scope === "external") {
    return (
      <OrgEditor
        outside={scope === "external"}
        top={scopePick}
        onDone={onDone}
        onClose={onClose}
      />
    );
  }
  if (scope === "pipelines") {
    return <StageEditor top={scopePick} onDone={onDone} onClose={onClose} />;
  }
  if (scope === "agents") {
    const selected = agents.find(
      (a) => (a.slug ?? a.id.replace(/^bot:/, "")) === agentSlug,
    );
    return (
      <SidePanel
        className="rr"
        title="New rule"
        target="panel:rule:new"
        onClose={onClose}
        foot={
          <>
            <Button
              variant="primary"
              disabled={!agentSlug}
              onClick={() => {
                onClose();
                void navigate({
                  to: `/team/${encodeURIComponent(agentSlug)}` as never,
                  search: { tab: "settings" } as never,
                });
              }}
            >
              Open agent
            </Button>
            <Button variant="quiet" onClick={onClose}>
              Cancel
            </Button>
          </>
        }
      >
        <section className="rail-sec rr-form">
          {scopePick}
          <Select
            label="Agent"
            options={agents.map((a) => ({
              value: a.slug ?? a.id.replace(/^bot:/, ""),
              label: a.name,
            }))}
            value={agentSlug}
            onValueChange={setAgentSlug}
            placeholder="Pick an agent"
          />
          <p className="row-sub">
            {selected
              ? `Wake rules for ${selected.name} live on its Settings page.`
              : "Pick an agent to edit its wake rules on its Settings page."}
          </p>
        </section>
      </SidePanel>
    );
  }

  // System: Edit existing Health rule (locked revision on edit)
  const askVal = healthDraft ? healthDraft.ask : (healthRule?.ask ?? "");
  const saveHealth = async () => {
    if (!healthRule) return;
    const rev = healthDraft ? healthDraft.revision : healthRule.revision;
    setBusy(true);
    setHealthConflict(null);
    try {
      await saveMonitor("system:health", {
        monitor_id: healthRule.id,
        revision: rev,
        ask: askVal.trim(),
        do: "file",
      });
      onDone();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const fresh = await queryClient
          .fetchQuery(placeMonitorsQuery("system:health"))
          .catch(() => null);
        const latest = fresh?.groups[0]?.monitors[0];
        const latestAsk = latest?.ask?.trim() || "Always runs";
        setHealthConflict(
          `Someone else updated this rule to "${latestAsk}". Review before saving again.`,
        );
        if (latest) setHealthDraft({ revision: latest.revision, ask: askVal });
      } else {
        throw err;
      }
    } finally {
      setBusy(false);
    }
  };
  return (
    <SidePanel
      className="rr"
      title={healthRule ? "Edit Health rule" : "Health rule"}
      target="panel:rule:new"
      onClose={onClose}
      foot={
        <>
          <Button
            variant="primary"
            busy={busy}
            disabled={!healthRule || !healthRule.can_edit}
            onClick={() => void saveHealth()}
          >
            Save
          </Button>
          <Button variant="quiet" onClick={onClose}>
            Cancel
          </Button>
        </>
      }
    >
      <section className="rail-sec rr-form">
        {scopePick}
        <Facts label="Health rule">
          <LabelValue label="When">On a health warning</LabelValue>
          <LabelValue label="Do">Create task for Agent Ops</LabelValue>
        </Facts>
        {healthConflict && (
          <p className="row-sub" role="alert">
            {healthConflict}
          </p>
        )}
        <Field
          label="Only if"
          area
          value={askVal}
          onValueChange={(v) => {
            if (!healthRule) return;
            setHealthDraft((cur) => ({
              revision: cur ? cur.revision : healthRule.revision,
              ask: v,
            }));
          }}
          placeholder="Leave blank to always run"
        />
      </section>
    </SidePanel>
  );
}

function OrgEditor({
  rule,
  outside,
  top,
  onDone,
  onClose,
}: {
  rule?: OrgRule;
  outside: boolean;
  top?: ReactNode;
  onDone: () => void;
  onClose: () => void;
}) {
  const actors = useIdentities()?.actors ?? [];
  const sources =
    useQuery({ ...ruleSourcesQuery, enabled: outside }).data ?? [];
  const existingWhere = rule?.where ?? [];
  const initialWhere = existingWhere.find((term) => INTERNAL_WHENS.some((option) => option.value === term)) ?? existingWhere[0] ?? null;
  const extraWhere = existingWhere.filter((term) => term !== initialWhere);
  const [text, setText] = useState(rule?.text ?? "");
  const [whereTerm, setWhereTerm] = useState<string | null>(initialWhere);
  const scopeOptions =
    initialWhere && !INTERNAL_WHENS.some((option) => option.value === initialWhere)
      ? [...INTERNAL_WHENS, { value: initialWhere, label: whereLabel(existingWhere) }]
      : INTERNAL_WHENS;
  const nextWhere = whereTerm === initialWhere
    ? existingWhere
    : whereTerm === "anywhere"
      ? ["anywhere"]
      : [...(whereTerm ? [whereTerm] : []), ...extraWhere];
  const [broken, setBroken] = useState<"block" | "escalate" | "warn">(
    rule?.if_broken ?? "block",
  );
  // under Ask first, nobody picked is the manager above whoever broke it
  const [reviewer, setReviewer] = useState<string>(
    rule?.reviewer ? `human:${rule.reviewer.id}` : MANAGER,
  );
  // every team, agent and person it names, not only the first
  const [who, setWho] = useState<string[]>(rule ? partiesOf(rule.who) : ["*"]);
  const [from, setFrom] = useState<string | null>(rule?.source?.id ?? null);
  const [fromName, setFromName] = useState("");
  const [fromKind, setFromKind] = useState<FromKind>("vendor");
  const [busy, setBusy] = useState(false);
  const people = [
    { value: MANAGER, label: "Manager" },
    ...actors
      .filter((a) => a.kind === "person")
      .map((a) => ({ value: a.id, label: a.name })),
  ];
  if (!people.some((p) => p.value === reviewer))
    people.push({ value: reviewer, label: rule?.reviewer?.name ?? "A person" });
  const fromOptions = [
    ...sources.map((x) => ({ value: x.id, label: x.name })),
    { value: NEW_FROM, label: "New…" },
  ];
  if (from && from !== NEW_FROM && !fromOptions.some((o) => o.value === from))
    fromOptions.unshift({
      value: from,
      label: rule?.source?.name ?? "This From",
    });
  const fromReady =
    !outside || (from === NEW_FROM ? !!fromName.trim() : !!from);
  const needsScope = broken === "block" && !nextWhere.length && !rule?.has_toward_scope;
  const ready = !!text.trim() && who.length > 0 && fromReady && !needsScope;

  const save = async () => {
    if (!ready) return;
    const whereChanged = !rule || whereTerm !== initialWhere;
    const org = {
      text: text.trim(),
      ifBroken: broken,
      ...(broken === "escalate" && reviewer !== MANAGER ? { reviewer } : {}),
      who,
      ...(outside
        ? {
            outside: true,
            ...(from === NEW_FROM
              ? { newSource: { name: fromName.trim(), kind: fromKind } }
              : from
                ? { source: from }
                : {}),
          }
        : {}),
      ...(whereChanged ? { where: nextWhere } : {}),
    };
    setBusy(true);
    const ok = await press(
      rule ? "rules.update" : "rules.add",
      rule ? { rule: rule.id, kind: "org", org } : { kind: "org", org },
    );
    setBusy(false);
    if (ok && rule) onDone();
  };

  return (
    <SidePanel
      className="rr"
      title={rule ? "Rule" : outside ? "New external rule" : "New rule"}
      target={rule ? `rule:${rule.id}` : "panel:rule:new"}
      onClose={onClose}
      foot={
        <>
          <Button
            variant="primary"
            busy={busy}
            disabled={!ready}
            onClick={() => save()}
          >
            {rule ? "Save" : "Add rule"}
          </Button>
          <Button variant="quiet" onClick={onDone}>
            Cancel
          </Button>
        </>
      }
    >
      <section className="rail-sec rr-form">
        {top}
        {!rule?.has_toward_scope && (
          <Select
            label="When"
            options={scopeOptions}
            value={whereTerm}
            placeholder={needsScope ? "Choose where this rule blocks" : "Every message or action"}
            onValueChange={setWhereTerm}
          />
        )}
        {extraWhere.length > 0 && whereTerm !== "anywhere" && (
          <p>Also applies {whereLabel(extraWhere)}.</p>
        )}
        {needsScope && (
          <p>For task handoffs, add a requirement to the pipeline stage the task leaves.</p>
        )}
        <Field
          label="Only if"
          area
          value={text}
          onValueChange={setText}
          placeholder="An agent emails a customer for the first time"
          autoFocus={!rule}
        />
        <PartyPick label="Who" value={who} onChange={setWho} />
        {outside && (
          <Select
            label="From"
            options={fromOptions}
            value={from}
            onValueChange={setFrom}
            placeholder="Pick one"
          />
        )}
        {outside && from === NEW_FROM && (
          <>
            <Field label="Name" value={fromName} onValueChange={setFromName} />
            <Segmented
              label="Kind"
              options={FROM_KINDS}
              value={fromKind}
              onValueChange={setFromKind}
            />
          </>
        )}
        <div className="rr-field">
          <span className="set-name">Do</span>
          <Segmented
            label="Do"
            options={BROKEN}
            value={broken}
            onValueChange={setBroken}
          />
        </div>
        {broken === "escalate" && (
          <Select
            label="Ask"
            options={people}
            value={reviewer}
            onValueChange={setReviewer}
          />
        )}
      </section>
    </SidePanel>
  );
}

// ---------------------------------------------------------------- a stage rule

function useStageRule(id: string) {
  const active = useQuery(stageRulesQuery("active"));
  const suggested = useQuery(stageRulesQuery("suggested"));
  const r =
    active.data?.items.find((x) => x.id === id) ??
    suggested.data?.items.find((x) => x.id === id);
  // a suggested change or retire names the rule in force it is about
  const was = r?.suggests
    ? active.data?.items.find((x) => x.id === r.suggests)
    : undefined;
  return { r, was, loading: active.isPending };
}

/** What a suggested change alters in the rule it replaces, part by part: [part, now, after]. */
export function stageDiff(
  was: StageRule,
  r: StageRule,
  team: (id: string) => string | undefined,
): [string, string, string][] {
  const a = stageParts(was, team);
  const b = stageParts(r, team);
  const ifs = (p: string[]) => (p.length > 2 ? (p[1] ?? "") : "Always");
  const where = (x: StageRule) =>
    x.scope === "company"
      ? "Every pipeline"
      : [x.pipeline_name, ...(x.stage_names ?? [])].filter(Boolean).join(", ");
  const rows: [string, string, string][] = [
    ["Name", was.name, r.name],
    ["On", where(was), where(r)],
    ["When", a[0] ?? "", b[0] ?? ""],
    ["Check", ifs(a), ifs(b)],
    ["Then", a[a.length - 1] ?? "", b[b.length - 1] ?? ""],
    ["Why", was.reason ?? "", r.reason ?? ""],
  ];
  return rows.filter(([, x, y]) => x !== y);
}

function StageView({ id, onClose }: { id: string; onClose: () => void }) {
  const { r, was, loading } = useStageRule(id);
  const teams = useQuery(teamsQuery).data ?? [];
  const [editing, setEditing] = useState(false);
  const remove = useConfirmRemove();
  const navigate = useNavigate();
  if (!r) return <Gone title="Rule" loading={loading} onClose={onClose} />;
  // A stage's Skip this stage when is saved with its pipeline: it is changed in the pipeline editor, never this form.
  const skip = isSkipRule(r);
  if (editing && !skip)
    return (
      <StageEditor
        rule={r}
        onDone={() => setEditing(false)}
        onClose={onClose}
      />
    );
  const parts = stageParts(r, (tid) => teams.find((g) => g.id === tid)?.name);
  const tmp = r.id.startsWith("tmp:");
  const edit = () =>
    skip
      ? void navigate({
          to: `/tasks/${encodeURIComponent(r.pipeline_id)}`,
          search: {
            panel: r.stages[0] ? `stage:${r.stages[0]}` : "pipeline",
          } as never,
        })
      : setEditing(true);
  return (
    <SidePanel
      className="rr"
      title={r.name || parts[0] || "Rule"}
      target={`rule:${r.id}`}
      onClose={onClose}
      actions={
        <Head
          can={r.can_edit !== false && r.status !== "suggested"}
          tmp={tmp}
          onEdit={edit}
          onRemove={() =>
            remove.confirm(
              r.name || "this rule",
              () => void press("rules.remove", { rule: r.id, kind: "stage" }),
            )
          }
        />
      }
    >
      <section className="rail-sec">
        <Facts label="About">
          <LabelValue label="When">{parts[0]}</LabelValue>
          {parts.length > 2 && (
            <LabelValue label="Check">{parts[1]}</LabelValue>
          )}
          <LabelValue label="Then">{parts[parts.length - 1]}</LabelValue>
          <LabelValue label="Pipeline">
            {r.scope === "company" ? "Every pipeline" : (r.pipeline_name ?? "")}
          </LabelValue>
          {r.not_acting && (
            <LabelValue label="Paused">{agentWords(r.not_acting)}</LabelValue>
          )}
          {r.updated_at && (
            <LabelValue label="Changed">{fmtDate(r.updated_at)}</LabelValue>
          )}
        </Facts>
      </section>
      {r.jev && (
        <section className="rail-sec">
          <h3>{skip ? "Skip this stage when" : "Decision model"}</h3>
          <p className="inst t-read">{r.jev}</p>
        </section>
      )}
      {r.reason && (
        <section className="rail-sec">
          <h3>Why</h3>
          <p className="inst t-read">{r.reason}</p>
        </section>
      )}
      {r.suggests && (
        <section
          className="rail-sec"
          aria-label={
            r.then_params?.retire ? "Suggested retire" : "Suggested change"
          }
        >
          <h3>
            {r.then_params?.retire ? "Suggested retire" : "Suggested change"}
          </h3>
          {!was ? (
            <Word>Gone</Word>
          ) : r.then_params?.retire ? (
            <p className="row-sub">
              {typeof r.then_params.retire === "string"
                ? r.then_params.retire
                : `Takes ${was.name || "this rule"} out of force`}
            </p>
          ) : (
            <Facts label="Changes">
              {stageDiff(
                was,
                r,
                (tid) => teams.find((g) => g.id === tid)?.name,
              ).map(([k, x, y]) => (
                <LabelValue key={k} label={k}>
                  <span className="rr-diff">
                    <del>{x || "None"}</del> → <ins>{y || "None"}</ins>
                  </span>
                </LabelValue>
              ))}
            </Facts>
          )}
        </section>
      )}
      {remove.node}
    </SidePanel>
  );
}

export type StageEvent = (typeof STAGE_EVENTS)[number]["value"];
type TimerKind = (typeof STAGE_TIMERS)[number]["value"];
type Then = (typeof STAGE_THENS)[number]["value"];

/** Where a new rule starts: its pipeline, stage and When, as a stage's Rules panel opens the editor. */
export interface StageRulePreset {
  pipeline: string;
  stage: string;
  event: StageEvent;
}

/** What Save asks first, or '' for nothing: fixed, or worked out from where the rule will act once saved. */
export type StageRuleConfirm =
  string | ((draft: { pipeline_id: string; stages: string[] }) => string);

/** The stage rule editor: its fields, and Add rule (or Save) and Cancel. `stay` keeps the page where it is after an add
    (a stage's Rules panel) and calls `onSaved` then too. */
export function useStageRuleForm({
  rule,
  preset,
  stay,
  confirm,
  onSaved,
  onCancel,
}: {
  rule?: StageRule;
  preset?: StageRulePreset;
  stay?: boolean;
  /** Asked once at Save before it is sent (how far a wide rule reaches), from the rule as it will be saved; '' asks
      nothing. Cancel sends nothing. */
  confirm?: StageRuleConfirm;
  onSaved?: () => void;
  onCancel: () => void;
}) {
  const pipelines = useQuery(pipelinesQuery).data ?? [];
  const [name, setName] = useState(rule?.name ?? "");
  const [pipeline, setPipeline] = useState(
    rule
      ? rule.scope !== "company"
        ? rule.pipeline_id
        : ""
      : (preset?.pipeline ?? ""),
  );
  const [stage, setStage] = useState(
    rule ? (rule.stages[0] ?? "") : (preset?.stage ?? ""),
  );
  const firstEvent = (rule?.event.split(",")[0] ??
    preset?.event ??
    "enters") as StageEvent;
  const [event, setEvent] = useState<StageEvent>(
    STAGE_EVENTS.some((e) => e.value === firstEvent) ? firstEvent : "enters",
  );
  const [timerKind, setTimerKind] = useState<TimerKind>(
    (rule?.timer?.kind as TimerKind | undefined) ?? "in_stage",
  );
  const [hours, setHours] = useState(String(rule?.timer?.hours ?? 24));
  const isMonitor = rule?.then === "monitor";
  // A question saved on a non-monitor stage rule before stage rules stopped asking the decision model.
  const [legacy, setLegacy] = useState(isMonitor ? "" : (rule?.jev ?? ""));
  const [ask, setAsk] = useState(isMonitor ? (rule?.jev ?? "") : "");
  const initialThen: Then =
    rule?.then === "monitor" && rule?.then_params?.do === "tell_manager"
      ? "tell_manager"
      : rule?.then && STAGE_THENS.some((t) => t.value === rule.then)
        ? (rule.then as Then)
        : "monitor";
  const [then, setThen] = useState<Then>(initialThen);
  const [reason, setReason] = useState(rule?.reason ?? "");
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState(false);
  const pipe = pipelines.find((p) => p.id === pipeline);
  // A rule watches stages: a new one names its stage. One from before on a whole pipeline or the company keeps that
  // choice while it is edited, since the server still takes it there.
  const wide = !!rule && !rule.stages.length;
  const timer = event === "timer";
  const h = Number(hours);
  const hoursValid = !timer || (Number.isFinite(h) && h >= 0.25);
  const ready = hoursValid && !legacy && (wide || !!stage);
  // A rule on several stages keeps them all unless another stage is picked: the stage picker shows only its first.
  const stages =
    rule && stage === (rule.stages[0] ?? "")
      ? rule.stages
      : stage
        ? [stage]
        : [];
  const question =
    typeof confirm === "function"
      ? confirm({ pipeline_id: pipeline, stages })
      : (confirm ?? "");

  const save = async () => {
    if (!ready) return;
    const fields = {
      ...(name.trim() ? { name: name.trim() } : {}),
      pipeline,
      stages,
      event:
        rule &&
        rule.event.includes(",") &&
        !timer &&
        rule.event.split(",")[0] === event
          ? rule.event
          : event,
      ...(timer ? { timerKind, timerHours: h } : {}),
      decisionModel:
        timer && (then === "monitor" || then === "tell_manager")
          ? ask.trim()
          : "",
      then: timer ? then : "block",
      ...(reason.trim() ? { reason: reason.trim() } : {}),
    };
    setBusy(true);
    const ok = await press(
      rule ? "rules.update" : "rules.add",
      rule
        ? { rule: rule.id, kind: "stage", stage: fields }
        : { kind: "stage", stage: fields, ...(stay ? { stay: true } : {}) },
    );
    setBusy(false);
    if (ok) onSaved?.();
  };

  const foot = (
    <>
      <Button
        variant="primary"
        busy={busy}
        disabled={!ready}
        onClick={() => (question ? setAsking(true) : save())}
      >
        {rule ? "Save" : "Add rule"}
      </Button>
      <Button variant="quiet" onClick={onCancel}>
        Cancel
      </Button>
      {question && (
        <Dialog
          open={asking}
          onOpenChange={(o) => !o && setAsking(false)}
          title={question}
          alert
          actions={
            <>
              <Button variant="quiet" onClick={() => setAsking(false)}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={() => {
                  setAsking(false);
                  void save();
                }}
              >
                {rule ? "Save" : "Add rule"}
              </Button>
            </>
          }
        />
      )}
    </>
  );

  const fields = (
    <>
      <Field
        label="Name"
        value={name}
        onValueChange={setName}
        autoFocus={!rule}
      />
      <Select
        label="Pipeline"
        options={[
          ...(wide && rule?.scope === "company"
            ? [{ value: "", label: "Every pipeline" }]
            : []),
          ...pipelines.map((p) => ({ value: p.id, label: p.name })),
        ]}
        placeholder="Pick a pipeline"
        value={pipeline}
        onValueChange={(v) => {
          setPipeline(v);
          setStage("");
        }}
      />
      {pipe && (
        <Select
          label="Stage"
          options={[
            ...(wide ? [{ value: "", label: "Every stage" }] : []),
            ...pipe.stages
              .filter((st) => !st.side)
              .map((st) => ({ value: st.id, label: st.name })),
          ]}
          placeholder="Pick a stage"
          value={stage}
          onValueChange={setStage}
        />
      )}
      <Select
        label="When"
        options={STAGE_EVENTS}
        value={event}
        onValueChange={setEvent}
      />
      {timer && (
        <>
          <Field
            label="Hours"
            type="number"
            value={hours}
            onValueChange={setHours}
            error={hoursValid ? undefined : "A quarter hour or more"}
          />
          <Select
            label="Timer"
            options={STAGE_TIMERS.map((x) => ({
              value: x.value,
              label: cap(x.label),
            }))}
            value={timerKind}
            onValueChange={setTimerKind}
          />
        </>
      )}
      {legacy && (
        <section aria-label="Decision model question">
          <p className="row-sub">
            This rule asks the decision model: “{legacy}”. A stage rule no
            longer asks it, so the rule does not act until the question is
            removed.
          </p>
          <Button variant="quiet" onClick={() => setLegacy("")}>
            Remove question
          </Button>
        </section>
      )}
      {timer ? (
        <>
          <Select
            label="Then"
            options={STAGE_THENS}
            value={then}
            onValueChange={setThen}
          />
          {(then === "monitor" || then === "tell_manager") && (
            <Field
              label="Only if"
              area
              value={ask}
              onValueChange={setAsk}
              placeholder="Leave blank to always run (free)"
            />
          )}
        </>
      ) : (
        <Facts>
          <LabelValue label="Then">Block</LabelValue>
        </Facts>
      )}
      <Field
        label="Why"
        area
        value={reason}
        onValueChange={setReason}
        placeholder="Said when the rule acts"
      />
    </>
  );

  return { fields, foot };
}

export function StageEditor({
  rule,
  preset,
  stay,
  confirm,
  top,
  onDone,
  onClose,
}: {
  rule?: StageRule;
  preset?: StageRulePreset;
  stay?: boolean;
  confirm?: StageRuleConfirm;
  top?: ReactNode;
  onDone: () => void;
  onClose: () => void;
}) {
  const form = useStageRuleForm({
    rule,
    preset,
    stay,
    confirm,
    onSaved: rule || stay ? onDone : undefined,
    onCancel: onDone,
  });
  return (
    <SidePanel
      className="rr"
      title={rule ? rule.name || "Rule" : "New rule"}
      target={rule ? `rule:${rule.id}` : "panel:rule:new"}
      onClose={onClose}
      foot={form.foot}
    >
      <section className="rail-sec rr-form">
        {top}
        {form.fields}
      </section>
    </SidePanel>
  );
}

// ---------------------------------------------------------------- a rule's history

/** A hold's state, as its row's mark says it: held until its reviewer sends it anyway or keeps it blocked. */
const HOLD_MARK: Record<string, string> = {
  held: "Waits on you",
  sent: "Sent anyway",
  kept: "Kept blocked",
};

/** What one version changed, in a word or two. */
function versionWords(v: RuleVersion): string {
  const a = v.after;
  const b = v.before;
  if (!b) return a?.status === "suggested" ? "Suggested" : "Added";
  if (!a) return "Removed";
  if (b.status !== a.status)
    return a.status === "active"
      ? "Added"
      : a.status === "retired"
        ? b.status === "suggested"
          ? "Set aside"
          : "Removed"
        : "Changed";
  const changed: [keyof OrgRule, string][] = [
    ["text", "Words"],
    ["who", "Who"],
    ["if_broken", "If broken"],
    ["exact_check", "Checked exactly"],
  ];
  const said = changed
    .filter(
      ([k]) => JSON.stringify(b[k] ?? null) !== JSON.stringify(a[k] ?? null),
    )
    .map(([, w]) => w);
  return said.length ? `Changed ${said.join(", ").toLowerCase()}` : "Changed";
}

/** Its holds from the last 30 days the reader may read, then its versions, newest first; each continues on More. */
function History({ id }: { id: string }) {
  const q = useQuery(ruleHistoryQuery(id));
  // later pages, read on More: each list keeps its own cursor
  const [more, setMore] = useState<{
    versions: RuleVersion[];
    holds: RuleHold[];
    versionsNext?: string | null;
    holdsNext?: string | null;
  }>({ versions: [], holds: [] });
  const [busy, setBusy] = useState(false);
  if (!q.data) return null;
  const versions = [...q.data.versions, ...more.versions];
  const holds = [...q.data.holds, ...more.holds];
  const versionsNext =
    more.versionsNext === undefined ? q.data.versions_next : more.versionsNext;
  const holdsNext =
    more.holdsNext === undefined ? q.data.holds_next : more.holdsNext;
  const next = async (part: "versions" | "holds", cursor: string) => {
    setBusy(true);
    try {
      const r = await ruleHistoryMore(id, part, cursor);
      setMore((m) =>
        part === "versions"
          ? {
              ...m,
              versions: [...m.versions, ...r.versions],
              versionsNext: r.versions_next ?? null,
            }
          : {
              ...m,
              holds: [...m.holds, ...r.holds],
              holdsNext: r.holds_next ?? null,
            },
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <section className="rail-sec" aria-label="Last 30 days">
        <h3>Last 30 days</h3>
        {holds.length ? (
          holds.map((h) => <HoldRow key={h.id} h={h} />)
        ) : (
          <p className="row-sub">No holds</p>
        )}
        {holdsNext && (
          <Button
            variant="quiet"
            busy={busy}
            onClick={() => void next("holds", holdsNext)}
          >
            More
          </Button>
        )}
      </section>
      {versions.length > 0 && (
        <section className="rail-sec" aria-label="Versions">
          <h3>Versions</h3>
          {versions.map((v) => (
            <Row
              key={v.id}
              className="hold"
              title={versionWords(v)}
              target={`version:${v.id}`}
            >
              <span className="hold-mark">{`v${v.after?.version ?? v.before?.version ?? ""}`}</span>
              <span className="row-title">{versionWords(v)}</span>
              <Face id={v.actor} />
              <Ago at={v.created_at} className="row-age" />
            </Row>
          ))}
          {versionsNext && (
            <Button
              variant="quiet"
              busy={busy}
              onClick={() => void next("versions", versionsNext)}
            >
              More
            </Button>
          )}
        </section>
      )}
    </>
  );
}

function HoldRow({ h }: { h: RuleHold }) {
  const ok = h.state === "sent";
  const mark = HOLD_MARK[h.state] ?? "Kept blocked";
  const title = h.to?.length
    ? h.to.join(", ")
    : h.operation
      ? agentWords(h.operation.replace(/[._]+/g, " "))
      : "A held step";
  return (
    <Row
      className="hold"
      title={title}
      href={h.task_id ? `/task/${encodeURIComponent(h.task_id)}` : undefined}
      target={`hold:${h.id}`}
    >
      <span className="hold-mark" title={mark}>
        {h.state === "held" ? (
          <FlowMark />
        ) : (
          <Icon name={ok ? "send" : "lock"} />
        )}
      </span>
      <span className="row-title">{title}</span>
      <Face id={h.author ?? null} />
      <Ago at={h.created_at} className="row-age" />
    </Row>
  );
}
