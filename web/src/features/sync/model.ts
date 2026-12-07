/* Two-way issue sync as the screens show it (backend/issue_sync.py): which links can sync, each tracker in its own
   words, why consent is refused or limited to the title, the banners a synced task shows while a field waits on a
   person, and the checks a status map passes before it is saved. Pure: no server, no React. */

export type Provider = 'jira' | 'linear';
export const PROVIDERS: readonly Provider[] = ['jira', 'linear'];

/** How a tracker names its parts: Jira has projects and statuses it moves between by transitions; Linear has teams and
    workflow states. */
export interface Words {
  provider: Provider;
  label: string;
  scope: string;
  status: string;
  statuses: string;
  /** What the scope field asks for. */
  scopeHint: string;
  /** How Tico changes an issue's status there. */
  sendLine: string;
}

const WORDS: Record<Provider, Words> = {
  jira: { provider: 'jira', label: 'Jira', scope: 'Project', status: 'Status', statuses: 'statuses', scopeHint: 'Project key, like ENG', sendLine: 'Tico moves the Jira issue through its transitions to the status its stage sends.' },
  linear: { provider: 'linear', label: 'Linear', scope: 'Team', status: 'Workflow state', statuses: 'workflow states', scopeHint: 'Team key, like ENG, or blank for every team', sendLine: "Tico sets the Linear issue's workflow state to the one its stage sends." },
};

export const isProvider = (v: unknown): v is Provider => v === 'jira' || v === 'linear';

/** A tracker's words; an unknown tracker by its own name. */
export function wordsFor(provider: string): Words {
  if (isProvider(provider)) return WORDS[provider];
  return { provider: provider as Provider, label: provider, scope: 'Scope', status: 'Status', statuses: 'statuses', scopeHint: '', sendLine: '' };
}

/** A task link as the sync screens read it (TaskLinkView). */
export interface SyncableLink {
  source?: string | null;
  item_type?: string | null;
  connection_id?: string | null;
}

/** A Jira or Linear issue linked through its connection: only such a link can sync. */
export const isSyncable = (l: SyncableLink): boolean => isProvider(l.source) && l.item_type === 'issue' && !!l.connection_id;

/* ---------------------------------------------------------------- consent */

/** What syncing would do (POST .../links/{lid}/sync with dry_run): `_preview` in backend/issue_sync.py. */
export interface SyncPreview {
  task_id: string;
  link_id: string;
  provider: string;
  connection_id: string;
  tenant_id: string;
  external_id: string;
  readers: {
    tico: { private: boolean; who: string; readers?: string[] };
    outside: { provider: string; site: string; scope: string; estimate: boolean; who: string };
  };
  start: {
    title: { tico: string; remote: string | null; differs: boolean | null };
    status: { tico: string | null; stage_id: string; maps_to: string | null; remote: string | null; remote_id: string | null; differs: boolean | null };
  };
  map_id: string | null;
  fields: ('title' | 'status')[];
  status_locked: 'release_closeout' | 'no_status_map' | 'title_only' | null;
  consent_hash: string;
}

export interface Refusal {
  title: string;
  text: string;
  /** The refusal names a link that could still sync once it is fixed elsewhere; never a title-only way round. */
  titleOnly: boolean;
}

/** Why consent is refused, from the server's Problem code, in words a person reads. Null for a code that is not a
    refusal of this link (a dropped connection): the dialog says the server's own words then. */
export function consentRefusal(code: string, detail: string, w: Words): Refusal | null {
  switch (code) {
    case 'counsel_page_copy':
      return { title: 'This task never syncs', text: 'It was copied from a page for the Rules Owner, so it stays in Tico.', titleOnly: false };
    case 'record_integration':
      return {
        title: `Needs the company's ${w.label} connection`,
        text: `Syncing goes only through a company connection with a shared read and write key, never a person's or an agent's own key.`,
        titleOnly: false,
      };
    case 'already_paired':
      return { title: 'This task already syncs', text: 'It syncs with another issue. Stop that sync first.', titleOnly: false };
    case 'issue_already_paired':
      return { title: 'Another task syncs with this issue', text: 'One issue syncs with one task. Stop the other sync first.', titleOnly: false };
    case 'tenant_mismatch':
      return { title: 'Another site', text: `This link is on another ${w.label} site than its connection.`, titleOnly: false };
    case 'not_an_issue':
      return { title: 'Not an issue', text: `Only a ${w.label} issue linked through its connection syncs.`, titleOnly: false };
    case 'forbidden':
      return { title: "You can't sync this task", text: detail, titleOnly: false };
    default:
      return null;
  }
}

export type LockChoice = 'title_only' | 'map' | 'both';
export interface Lock {
  line: string;
  choices: LockChoice[];
}

/** Why only the title would sync, and what the person can do about it. */
export function lockOf(locked: SyncPreview['status_locked'], w: Words): Lock | null {
  switch (locked) {
    case 'release_closeout':
      return { line: `Release close-out sets this issue's ${w.status.toLowerCase()}. Only the title syncs.`, choices: [] };
    case 'no_status_map':
      return { line: `This pipeline has no ${w.status.toLowerCase()} mapping for ${w.label} yet.`, choices: ['title_only', 'map'] };
    case 'title_only':
      return { line: 'Only the title syncs.', choices: ['both'] };
    default:
      return null;
  }
}

/* ---------------------------------------------------------------- a synced task */

export interface SyncHold {
  field?: string;
  code: string;
  line: string;
  detail: Record<string, unknown>;
  owner?: string;
  waited_at?: string | null;
  /** A status hold's names (the server's pair view): the stage on Tico's side and its target, the tracker's status. */
  names?: { local?: string; remote?: string; target?: string };
  /** What the hold shows, as a key: an answer sent with it is refused (hold_changed) once the hold shows more. */
  seen?: string;
}

export interface SyncField {
  field: 'title' | 'status';
  state: string;
  shown: 'matching' | 'sending' | 'needs_you' | 'off';
  needs_owner: number;
  line: string;
  reason?: string | null;
  hold?: SyncHold;
}

/** The task's pair (GET /api/v2/tasks/{tid}/sync): `pair_view` in backend/issue_sync.py. */
export interface SyncPair {
  id: string;
  link_id: string;
  task_id: string;
  provider: string;
  external_key: string;
  state: 'active' | 'paused' | 'detached';
  owner: string;
  paused_line: string | null;
  fields: SyncField[];
}

/** The answers POST /api/v2/tasks/{tid}/sync/resolve takes, and the three the banner adds: stop syncing, confirm a
    paused sync again, open the status mapping. */
export type Choice = 'move_as_me' | 'keep_tico' | 'keep_external' | 'wait' | 'retry' | 'stop' | 'confirm' | 'map';

export interface BannerAction {
  choice: Choice;
  label: string;
  primary?: boolean;
}

export type BannerKind = 'paused' | 'held' | 'conflict' | 'unsure' | 'refused' | 'unmapped';

export interface Banner {
  kind: BannerKind;
  field: 'title' | 'status' | null;
  title: string;
  line: string;
  actions: BannerAction[];
  /** Held: the checks the move did not meet. */
  missing?: string[];
  /** Both changed: each side's value. */
  sides?: { tico: string; remote: string };
  /** Refused: the tracker's own reason. */
  reason?: string;
  /** Refused: where to open the issue in the tracker. */
  open?: string;
  /** The hold's key as shown, sent with the answer. */
  seen?: string;
}

const text = (v: unknown): string => (typeof v === 'string' ? v : v == null ? '' : String(v));
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(text).filter(Boolean) : []);

function banner(f: SyncField, w: Words, url: string): Banner | null {
  const hold = f.hold;
  if (!hold || !f.needs_owner || f.state === 'off') return null;
  const d = hold.detail ?? {};
  const keepTico: BannerAction = { choice: 'keep_tico', label: "Keep Tico's" };
  const keepThem: BannerAction = { choice: 'keep_external', label: `Keep ${w.label}'s` };
  const base = { field: f.field, line: hold.line || f.line, seen: hold.seen };
  switch (hold.code) {
    case 'held': {
      // Moving it as you needs the stage the issue's status maps in to; one that maps nowhere leaves only Tico's side.
      const send: BannerAction = { choice: 'keep_tico', label: f.field === 'status' ? "Send Tico's status" : "Send Tico's title" };
      const actions: BannerAction[] = f.field === 'status' && d.target ? [{ choice: 'move_as_me', label: 'Move it as me', primary: true }, send] : [{ ...send, primary: true }];
      return { ...base, kind: 'held', title: 'Held by Tico', missing: list(d.missing), actions: [...actions, { choice: 'wait', label: 'Wait' }] };
    }
    case 'conflict':
    case 'start_differs':
      return {
        ...base,
        kind: 'conflict',
        title: hold.code === 'conflict' ? 'Both changed' : 'Different on each side',
        sides: { tico: hold.names?.local || text(d.local), remote: hold.names?.remote || text(d.remote) },
        actions: [keepTico, keepThem, { choice: 'stop', label: 'Stop syncing' }],
      };
    case 'unknown':
      return { ...base, kind: 'unsure', title: `Unsure it reached ${w.label}`, actions: [{ choice: 'retry', label: 'Check again', primary: true }, keepTico, keepThem] };
    case 'failed':
      return { ...base, kind: 'refused', title: `${w.label} refused the change`, reason: text(d.error), open: url, actions: [{ choice: 'retry', label: 'Try again' }] };
    case 'too_long':
      return { ...base, kind: 'refused', title: `${w.label} refused the title`, reason: hold.line, open: url, actions: [keepThem] };
    case 'unmapped_status':
    case 'remap':
      return { ...base, kind: 'unmapped', title: `${w.status} not mapped`, actions: [{ choice: 'map', label: 'Map it', primary: true }, { choice: 'wait', label: 'Wait' }] };
    default:
      return { ...base, kind: 'unsure', title: 'Check needed', actions: [{ choice: 'retry', label: 'Check again' }, keepTico, keepThem] };
  }
}

/** What the task shows about its sync: one banner while the pair is paused, else one per field that waits on a
    person (a field its owner chose to wait on shows nothing until it changes again). `url`: the issue's link. */
export function banners(pair: SyncPair | null | undefined, url = ''): Banner[] {
  if (!pair || pair.state === 'detached') return [];
  const w = wordsFor(pair.provider);
  if (pair.state === 'paused') {
    return [
      {
        kind: 'paused',
        field: null,
        title: 'Sync paused',
        line: pair.paused_line || `Tico stopped syncing with ${w.label}. Confirm to start again.`,
        actions: [{ choice: 'confirm', label: 'Confirm sync', primary: true }, { choice: 'stop', label: 'Stop syncing' }],
      },
    ];
  }
  return pair.fields.map((f) => banner(f, w, url)).filter((b): b is Banner => b !== null);
}

/* ---------------------------------------------------------------- the status map */

export interface TrackerStatus {
  id: string;
  name: string;
  category: string;
}

/** One row being edited: a stage (or `__done__`, finishing the task) and a status, each way on or off. */
export interface MapDraftRow {
  stage_id: string;
  status_id: string;
  inbound: boolean;
  outbound: boolean;
}

export interface MapRow extends MapDraftRow {
  status_name: string;
  category: string;
}

export const DONE = '__done__';

export interface RowCheck {
  error?: string;
  note?: string;
}

/** Each row's error (the server would refuse it) or note (allowed, worth saying), and whether the map can be saved.
    A status moves a task to one stage only, and a stage sends one status only; two stages may send the same status,
    but only one can take it back. */
export function checkMap(rows: MapDraftRow[], stages: { id: string; name: string }[], names: Record<string, string>, w: Words): { ok: boolean; rows: RowCheck[] } {
  const stageName = (id: string) => stages.find((s) => s.id === id)?.name ?? id;
  const statusName = (id: string) => names[id] || id;
  const out: RowCheck[] = rows.map(() => ({}));
  rows.forEach((r, i) => {
    if (!r.status_id) return;
    const others = rows.map((o, j) => ({ o, j })).filter(({ o, j }) => j !== i && o.status_id);
    const takenBy = others.find(({ o }) => r.inbound && o.inbound && o.status_id === r.status_id);
    const sentAlready = others.find(({ o, j }) => j < i && r.outbound && o.outbound && o.stage_id === r.stage_id);
    if (takenBy) out[i] = { error: `${statusName(r.status_id)} already moves a task to ${stageName(takenBy.o.stage_id)}` };
    else if (sentAlready) out[i] = { error: `${stageName(r.stage_id)} already sends ${statusName(sentAlready.o.status_id)}` };
    else {
      const alsoSent = others.find(({ o }) => r.outbound && o.outbound && o.status_id === r.status_id && o.stage_id !== r.stage_id);
      if (alsoSent) out[i] = { note: `${stageName(alsoSent.o.stage_id)} also sends ${statusName(r.status_id)} to ${w.label}` };
    }
  });
  return { ok: out.every((c) => !c.error), rows: out };
}

/** The stages no row sends out: a task in one of them is not shown in the tracker. */
export function unshown(rows: MapDraftRow[], stages: { id: string }[]): string[] {
  return stages.filter((s) => !rows.some((r) => r.stage_id === s.id && r.outbound && r.status_id)).map((s) => s.id);
}

/** The rows a save sends: those with a status, with the status's name and category as the tracker gave them. */
export function rowsToSave(rows: MapDraftRow[], statuses: TrackerStatus[]): MapRow[] {
  return rows
    .filter((r) => r.status_id)
    .map((r) => {
      const s = statuses.find((x) => x.id === r.status_id);
      return { stage_id: r.stage_id, status_id: r.status_id, status_name: s?.name ?? '', category: s?.category ?? '', inbound: r.inbound, outbound: r.outbound };
    });
}
