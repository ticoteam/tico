import type { AnyRouter } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { defineAction } from '@/actions';
import {
  closeGoal,
  handBackGoalColour,
  moveGoal,
  setGoalColour,
  createGoal,
  createProduct,
  createRisk,
  decideProposal,
  moveTeammate,
  setTeamLead,
  updateGoal,
  updateProduct,
  updateRisk,
} from './queries';

/* Every change and every move a person makes on Company, Goals, Products and Risk. Panels live in `?panel=`, so
   Back closes them; a change is shown first and taken back if the server refuses it. */

const id = z.string().check(z.minLength(1), z.maxLength(200));
const actor = z.string().check(z.minLength(1), z.maxLength(200), z.regex(/^(human|bot):\S+$/), z.describe('human:<id> or bot:<slug>'));
/** A goal's owner may also be the company itself (backend/goals.py COMPANY). */
const goalOwner = z.string().check(z.minLength(1), z.maxLength(200), z.regex(/^((human|bot):\S+|company)$/), z.describe('company, human:<id> or bot:<slug>'));
const day = z.string().check(z.regex(/^\d{4}-\d{2}-\d{2}$/), z.describe('a date, 2026-12-31'));

const ALIGNMENT = '/alignment';
const go = (router: AnyRouter, to: string, search: Record<string, string> = {}) => router.navigate({ to, search });

// ---------------------------------------------------------------- views

export const openStage = defineAction({
  id: 'company.openStage',
  title: 'Open a stage on the Floor',
  kind: 'view',
  input: z.strictObject({ pipeline: id, stage: id }),
  run: ({ router }, { pipeline, stage }) => go(router, '/company', { panel: `stage:${pipeline}:${stage}` }),
  did: () => 'Opened the stage',
  target: ({ stage }) => ({ kind: 'stage', id: stage }),
});

export const closePanel = defineAction({
  id: 'company.closePanel',
  title: 'Close the panel',
  kind: 'view',
  input: z.strictObject({}),
  run: ({ router }) =>
    router.navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, panel: undefined }) }),
  did: () => 'Closed the panel',
});

/** A form or a record in this page's panel: 'goal-new', 'new' (a product or a risk), a product's key. */
export const openPanel = defineAction({
  id: 'company.openPanel',
  title: 'Open a panel',
  kind: 'view',
  input: z.strictObject({ panel: z.string().check(z.minLength(1), z.maxLength(200)) }),
  run: ({ router }, { panel }) => router.navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, panel }) }),
  did: () => 'Opened the panel',
  target: ({ panel }) => ({ kind: 'panel', id: panel }),
});

export const openTeammate = defineAction({
  id: 'company.openTeammate',
  title: 'Open a teammate',
  kind: 'view',
  input: z.strictObject({ who: id }),
  run: ({ router }, { who }) => router.navigate({ to: `/team/${encodeURIComponent(who)}` }),
  did: () => 'Opened the teammate',
  target: ({ who }) => ({ kind: 'page', id: `/team/${who}` }),
});

export const openGoal = defineAction({
  id: 'goals.open',
  title: 'Open a goal',
  kind: 'view',
  input: z.strictObject({ goal: id }),
  run: ({ router }, { goal }) => go(router, ALIGNMENT, { goal }),
  did: () => 'Opened the goal',
  target: ({ goal }) => ({ kind: 'goal', id: goal }),
});

export const openProduct = defineAction({
  id: 'products.open',
  title: 'Open a product',
  kind: 'view',
  input: z.strictObject({ product: id }),
  run: ({ router }, { product }) => go(router, '/company/products', { panel: product }),
  did: () => 'Opened the product',
  target: ({ product }) => ({ kind: 'product', id: product }),
});

export const openRisk = defineAction({
  id: 'risk.open',
  title: 'Open a risk',
  kind: 'view',
  input: z.strictObject({ risk: id }),
  run: ({ router }, { risk }) => go(router, '/company/risk', { risk }),
  did: () => 'Opened the risk',
  target: ({ risk }) => ({ kind: 'risk', id: risk }),
});

export const openMatter = defineAction({
  id: 'risk.openMatter',
  title: 'Open a matter',
  kind: 'view',
  input: z.strictObject({ task: id }),
  run: ({ router }, { task }) =>
    router.navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, panel: `matter:${task}` }) }),
  did: () => 'Opened the matter',
  target: ({ task }) => ({ kind: 'matter', id: task }),
});

// ---------------------------------------------------------------- goals

export const goalCreate = defineAction({
  id: 'goals.create',
  title: 'Add a goal',
  kind: 'change',
  input: z.strictObject({ title: z.string().check(z.minLength(1), z.maxLength(300)), owner: goalOwner, parent: z.optional(id) }),
  run: (_ctx, { title, owner, parent }) => createGoal({ title, owner, parent_id: parent ?? null }),
  did: ({ title }) => `Added “${title}”`,
  target: (_input, out) => (out ? { kind: 'goal', id: out.goal.id } : null),
});

export const goalUpdate = defineAction({
  id: 'goals.update',
  title: 'Change a goal',
  kind: 'change',
  input: z.strictObject({ goal: id, title: z.optional(z.string().check(z.minLength(1), z.maxLength(300))), owner: z.optional(goalOwner), body: z.optional(z.string().check(z.maxLength(4000))) }),
  run: (_ctx, { goal, ...patch }) => updateGoal(goal, patch),
  did: () => 'Changed the goal',
  target: ({ goal }) => ({ kind: 'goal', id: goal }),
});

export const goalClose = defineAction({
  id: 'goals.close',
  title: 'Close a goal',
  kind: 'change',
  input: z.strictObject({ goal: id, status: z.enum(['done', 'dropped'] as const) }),
  run: (_ctx, { goal, status }) => closeGoal(goal, status),
  did: ({ status }) => (status === 'done' ? 'Marked the goal done' : 'Archived the goal'),
});

export const goalColour = defineAction({
  id: 'goals.setColour',
  title: 'Set a goal’s colour by hand',
  kind: 'change',
  input: z.strictObject({ goal: id, colour: z.enum(['green', 'yellow', 'red'] as const) }),
  run: (_ctx, { goal, colour }) => setGoalColour(goal, colour),
  did: ({ colour }) => `Set it ${colour}`,
  target: ({ goal }) => ({ kind: 'goal', id: goal }),
});

export const goalAutoColour = defineAction({
  id: 'goals.autoColour',
  title: 'Hand a goal’s colour back to its check-ins',
  kind: 'change',
  input: z.strictObject({ goal: id }),
  run: (_ctx, { goal }) => handBackGoalColour(goal),
  did: () => 'Handed the colour back',
  target: ({ goal }) => ({ kind: 'goal', id: goal }),
});

export const goalMove = defineAction({
  id: 'goals.move',
  title: 'Move a goal to a teammate, or within their goals',
  kind: 'change',
  input: z.strictObject({ goal: id, owner: goalOwner, order: z.array(id).check(z.minLength(1), z.maxLength(100)) }),
  run: (_ctx, { goal, owner, order }) => moveGoal(goal, owner, order),
  did: () => 'Moved the goal',
  target: ({ goal }) => ({ kind: 'goal', id: goal }),
});

/** Yes or no on what a teammate proposes for a goal (new words, a flag, a why). */
export const goalDecide = defineAction({
  id: 'goals.decide',
  title: 'Decide a proposal on a goal',
  kind: 'change',
  input: z.strictObject({ proposal: id, decision: z.enum(['confirm', 'reject'] as const) }),
  run: (_ctx, { proposal, decision }) => decideProposal(proposal, decision),
  did: ({ decision }) => (decision === 'confirm' ? 'Said yes' : 'Said no'),
  target: (_input, out) => (out?.proposal.goal_id ? { kind: 'goal', id: out.proposal.goal_id } : null),
});

// ---------------------------------------------------------------- products and risk

export const PRODUCT_FIELDS = ['kind', 'status', 'tax_kind', 'owner_teammate'] as const;

export const productCreate = defineAction({
  id: 'products.create',
  title: 'Add a product',
  kind: 'change',
  input: z.strictObject({ name: z.string().check(z.minLength(1), z.maxLength(200)) }),
  run: (_ctx, { name }) => createProduct(name),
  did: ({ name }) => `Added ${name}`,
  target: (_input, out) => (out ? { kind: 'product', id: out.product.key } : null),
});

export const productUpdate = defineAction({
  id: 'products.update',
  title: 'Change a product',
  kind: 'change',
  input: z.strictObject({ product: id, field: z.enum(PRODUCT_FIELDS), value: z.string().check(z.maxLength(200)) }),
  run: (_ctx, { product, field, value }) => updateProduct(product, { [field]: value }),
  did: () => 'Saved',
  target: ({ product, field }) => ({ kind: 'fact', id: `${product}:${field}` }),
});

/** Risk as its risks, or as one table of disputes: the switch in Risk's head. */
export const riskView = defineAction({
  id: 'risk.view',
  title: 'Show Risk as risks or as disputes',
  kind: 'view',
  input: z.strictObject({ view: z.enum(['risks', 'disputes'] as const) }),
  run: ({ router }, { view }) => go(router, view === 'disputes' ? '/company/risk/disputes' : '/company/risk'),
  did: ({ view }) => (view === 'disputes' ? 'Showed disputes' : 'Showed risks'),
  target: () => ({ kind: 'page', id: '/company/risk' }),
});

export const riskCreate = defineAction({
  id: 'risk.create',
  title: 'Add a risk',
  kind: 'change',
  input: z.strictObject({ label: z.string().check(z.minLength(1), z.maxLength(200)) }),
  run: (_ctx, { label }) => createRisk(label),
  did: ({ label }) => `Added ${label}`,
  target: (_input, out) => (out ? { kind: 'risk', id: out.risk.id } : null),
});

export const riskUpdate = defineAction({
  id: 'risk.update',
  title: 'Change a risk',
  kind: 'change',
  input: z.strictObject({ risk: id, version: z.int().check(z.minimum(0)), label: z.optional(z.string().check(z.minLength(1), z.maxLength(200))), owner: z.optional(actor) }),
  run: (_ctx, { risk, version, ...patch }) => updateRisk(risk, patch, version),
  did: () => 'Changed the risk',
  target: ({ risk }) => ({ kind: 'risk', id: risk }),
});

// ---------------------------------------------------------------- the team chart's changes, for agents and Tico

/** Into another group, or out of its group (`to` empty). The owner moves anyone; a lead within what it leads. */
export const orgMove = defineAction({
  id: 'org.move',
  title: 'Move a teammate to another group',
  kind: 'change',
  input: z.strictObject({ who: actor, from: z.string().check(z.maxLength(200)), to: z.string().check(z.maxLength(200)) }),
  can: (_ctx, { from, to }) => from !== to && !!(from || to),
  run: (_ctx, { who, from, to }) => moveTeammate(who, from, to),
  did: () => 'Moved the teammate',
  target: ({ who }) => ({ kind: 'mate', id: who }),
});

/** A teammate becomes its group's lead, replacing the one it had, or the group has no lead (`who` empty). The owner and
    Admins only; the lead must be in the group (backend/groups.py update). */
export const orgLead = defineAction({
  id: 'org.lead',
  title: "Set or clear a team's lead",
  kind: 'change',
  input: z.strictObject({ group: z.string().check(z.minLength(1), z.maxLength(200)), who: z.union([actor, z.literal('')]) }),
  run: (_ctx, { group, who }) => setTeamLead(group, who),
  did: ({ who }) => (who ? 'Made the lead' : 'Cleared the lead'),
  target: ({ who }) => (who ? { kind: 'mate', id: who } : null),
});

// ---------------------------------------------------------------- tier 2 gaps: Needs you, records

import {
  addMatter,
  addMatterFile,
  decideNeed,
  editRisk,
  listValues,
  markDate,
  productsQuery,
  riskQuery,
  setProductList,
  updateProduct as renameProduct,
  type DateMark,
} from './queries';

/** Yes or no on what waits on you in Goals: a suggested change to a goal. */
export const goalsAnswer = defineAction({
  id: 'goals.answer',
  title: 'Answer a suggestion that waits on you in Goals',
  kind: 'change',
  input: z.strictObject({ proposal: id, decision: z.enum(['confirm', 'reject'] as const) }),
  run: (_ctx, { proposal, decision }) => decideNeed(proposal, decision),
  did: ({ decision }) => (decision === 'confirm' ? 'Approved it' : 'Rejected it'),
  target: () => ({ kind: 'panel', id: 'needs' }),
});

export const riskEdit = defineAction({
  id: 'risk.edit',
  title: "Change a risk's name and page",
  kind: 'change',
  input: z.strictObject({ risk: id, version: z.int().check(z.minimum(0)), label: z.string().check(z.minLength(1), z.maxLength(200)), markdown: z.string().check(z.maxLength(20000)) }),
  run: (_ctx, { risk, version, label, markdown }) => editRisk(risk, label.trim(), markdown, version),
  did: () => 'Changed the risk',
  target: ({ risk }) => ({ kind: 'risk', id: risk }),
});

const MATTER_KINDS = ['dispute', 'request', 'notice', 'incident'] as const;

/** A new matter under a risk: a task that carries the risk, with its kind. */
export const riskAddMatter = defineAction({
  id: 'risk.addMatter',
  title: 'Add a matter to a risk',
  kind: 'change',
  input: z.strictObject({ risk: id, title: z.string().check(z.minLength(1), z.maxLength(300)), kind: z.enum(MATTER_KINDS) }),
  run: async ({ queryClient }, { risk, title, kind }) => {
    const d = await queryClient.ensureQueryData(riskQuery(risk));
    return addMatter({ id: risk, key: d.risk.key }, title.trim(), kind);
  },
  did: ({ title }) => `Added ${title}`,
  target: ({ risk }) => ({ kind: 'risk', id: risk }),
});

/** One occurrence of a risk's date: met with proof (a link or a file), waived (with why) or missed. */
export const riskMarkDate = defineAction({
  id: 'risk.markDate',
  title: "Mark a risk's date met with proof, waived or missed",
  kind: 'change',
  input: z.strictObject({
    risk: id,
    date: id,
    on: day,
    how: z.enum(['proof', 'waived', 'missed'] as const),
    link: z.optional(z.string().check(z.maxLength(2000), z.regex(/^https:\/\/\S+$/i), z.describe('a link, https://…'))),
    file: z.optional(id),
    note: z.optional(z.string().check(z.maxLength(2000))),
  }),
  // A waiver is a person's own call (backend/rule_due.py: "waived, a person, with a note"); proof needs a link or a file.
  can: (ctx, i) => (i.how === 'waived' ? ctx.via !== 'tico' && !!i.note?.trim() : i.how === 'missed' || !!(i.link || i.file)),
  run: (_ctx, { risk, date, on, how, link, file, note }) => {
    const mark: DateMark =
      how === 'proof' ? { proof: link ? { kind: 'link', ref: link } : { kind: 'file', ref: file ?? '' } } : { outcome: how, ...(note?.trim() && { note: note.trim() }) };
    return markDate(risk, date, on, mark);
  },
  did: ({ how }) => (how === 'proof' ? 'Added the proof' : how === 'waived' ? 'Waived it' : 'Marked it missed'),
  target: ({ date }) => ({ kind: 'date', id: date }),
});

/** A file from the person's disk, only from a click or a drop. */
const picked = z.custom<File>((v) => typeof File !== 'undefined' && v instanceof File, 'expected a file');

/* The file comes from the person's own disk, so only their press adds it. */
export const riskAddFile = defineAction({
  id: 'risk.addFile',
  title: "Add a file to a matter",
  kind: 'change',
  tico: false,
  input: z.strictObject({ task: id, file: picked }),
  run: (_ctx, { task, file }) => addMatterFile(task, file),
  did: ({ file }) => `Added ${file.name}`,
  target: ({ task }) => ({ kind: 'matter', id: task }),
});

export const productRename = defineAction({
  id: 'products.rename',
  title: 'Rename a product',
  kind: 'change',
  input: z.strictObject({ product: id, name: z.string().check(z.minLength(1), z.maxLength(200)) }),
  run: (_ctx, { product, name }) => renameProduct(product, { name: name.trim() }),
  did: ({ name }) => `Renamed it ${name}`,
  target: ({ product }) => ({ kind: 'product', id: product }),
});

const LISTS = ['agreements', 'repositories', 'depends_on'] as const;
const listInput = z.strictObject({ product: id, field: z.enum(LISTS), value: z.string().check(z.minLength(1), z.maxLength(200)) });

/** An agreement, a repository or a vendor onto a product: by id, or by name (a new record of that name is made). */
export const productAddTo = defineAction({
  id: 'products.addTo',
  title: "Add an agreement, a repository or a vendor to a product",
  kind: 'change',
  input: listInput,
  run: async ({ queryClient }, { product, field, value }) => {
    const p = (await queryClient.ensureQueryData(productsQuery)).products.find((x) => x.key === product);
    return setProductList(product, field, [...(p ? listValues(p, field) : []), value.trim()]);
  },
  did: ({ value }) => `Added ${value}`,
  target: ({ product, field }) => ({ kind: 'fact', id: `${product}:${field}` }),
});

export const productRemoveFrom = defineAction({
  id: 'products.removeFrom',
  title: "Take an agreement, a repository or a vendor off a product",
  kind: 'change',
  input: listInput,
  run: async ({ queryClient }, { product, field, value }) => {
    const p = (await queryClient.ensureQueryData(productsQuery)).products.find((x) => x.key === product);
    return setProductList(product, field, (p ? listValues(p, field) : []).filter((v) => v !== value));
  },
  did: () => 'Removed it',
  target: ({ product, field }) => ({ kind: 'fact', id: `${product}:${field}` }),
});

// ---------------------------------------------------------------- a matter's own facts

import { addMatterDate, changeMatterDate, removeMatterDate, setMatter, type MatterFacts } from './queries';

const fact = (max: number) => z.optional(z.nullable(z.string().check(z.maxLength(max))));

/** A matter's facts, each saved as it changes: kind, side, party, amount claimed (cents) and its currency, claim,
    forum, product, and its first date's not before (never a deadline), due by and what they are for. Null clears one.
    Ordinary work on a task, so Tico may do it too. */
export const riskSetMatter = defineAction({
  id: 'risk.setMatter',
  title: "Change a matter's facts",
  kind: 'change',
  input: z.strictObject({
    task: id,
    version: z.optional(z.int().check(z.minimum(0))),
    kind: z.optional(z.nullable(z.enum(MATTER_KINDS))),
    side: z.optional(z.nullable(z.enum(['theirs', 'ours'] as const))),
    party: z.optional(z.nullable(id)),
    party_name: z.optional(z.string().check(z.maxLength(300))),
    amount: z.optional(z.nullable(z.int().check(z.minimum(0)))),
    currency: z.optional(z.nullable(z.string().check(z.regex(/^[A-Za-z]{3}$/), z.describe('three letters, USD')))),
    claim: fact(2000),
    forum: fact(200),
    product: z.optional(z.nullable(z.string().check(z.minLength(1), z.maxLength(256)))),
    product_name: z.optional(z.string().check(z.maxLength(300))),
    starts_at: z.optional(z.nullable(z.string().check(z.maxLength(40), z.describe('not before: a day 2026-11-19, or a time')))),
    due_at: z.optional(z.nullable(z.string().check(z.maxLength(40), z.describe('due by: a day 2026-11-26, or a time')))),
    dates_label: fact(120),
  }),
  run: (_ctx, { task, version, party, party_name, product, product_name, currency, ...rest }) => {
    const facts = Object.fromEntries(Object.entries(rest).filter(([, v]) => v !== undefined)) as MatterFacts;
    if (party !== undefined) facts.party_entity_id = party;
    if (product !== undefined) facts.product_id = product;
    if (currency !== undefined) facts.currency = currency?.toUpperCase() ?? null;
    return setMatter(task, facts, version, { party: party_name, product: product_name });
  },
  did: () => 'Saved',
  target: ({ task }) => ({ kind: 'matter', id: task }),
});

const when = (what: string) => z.optional(z.nullable(z.string().check(z.maxLength(40), z.describe(what))));

/** A matter's key date (a hearing, discovery due): what it is for, not before (never a deadline) and due by, at least
    one of the two. Ordinary work on a task, so Tico may do it too. */
export const riskAddDate = defineAction({
  id: 'risk.addDate',
  title: 'Add a date to a matter',
  kind: 'change',
  input: z.strictObject({
    task: id,
    label: z.optional(z.string().check(z.maxLength(120))),
    starts_at: when('not before: a day 2026-12-08, or a time'),
    due_at: when('due by: a day 2026-12-15, or a time'),
  }),
  can: (_ctx, i) => !!(i.starts_at || i.due_at),
  run: (_ctx, { task, ...facts }) => addMatterDate(task, facts),
  did: ({ label }) => (label?.trim() ? `Added ${label.trim()}` : 'Added the date'),
  target: ({ task }) => ({ kind: 'matter', id: task }),
});

/** A matter's key date changed, or marked done (off the calendar) or open again. Null clears a date. */
export const riskChangeDate = defineAction({
  id: 'risk.changeDate',
  title: "Change a matter's date, or mark it done",
  kind: 'change',
  input: z.strictObject({
    task: id,
    date: id,
    label: z.optional(z.string().check(z.maxLength(120))),
    starts_at: when('not before: a day 2026-12-08, or a time'),
    due_at: when('due by: a day 2026-12-15, or a time'),
    done: z.optional(z.boolean()),
  }),
  run: (_ctx, { task, date, ...facts }) => changeMatterDate(task, date, Object.fromEntries(Object.entries(facts).filter(([, v]) => v !== undefined))),
  did: ({ done }) => (done === true ? 'Marked it done' : done === false ? 'Opened it again' : 'Saved'),
  target: ({ task }) => ({ kind: 'matter', id: task }),
});

export const riskRemoveDate = defineAction({
  id: 'risk.removeDate',
  title: "Remove a matter's date",
  kind: 'change',
  input: z.strictObject({ task: id, date: id }),
  run: (_ctx, { task, date }) => removeMatterDate(task, date),
  did: () => 'Removed the date',
  target: ({ task }) => ({ kind: 'matter', id: task }),
});
