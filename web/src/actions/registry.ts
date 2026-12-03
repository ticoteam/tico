import * as base from './base';
import { inputJson, type JsonSchema } from './input';
import { AREAS, IDS } from './owners';
import { isAction, type AnyAction } from './types';

type Sources = Record<string, Record<string, unknown> | undefined>;

/** Adds each defined action a file exports to `all`, refusing an id another file already defined. */
function addFrom(all: Map<string, AnyAction>, from: Map<string, string>, file: string, mod: Record<string, unknown> | undefined): void {
  // A file not loaded yet costs its own actions, never every page (v0.6.282).
  if (mod == null) {
    console.error(`actions: ${file} had not loaded when the registry was built; its actions are missing`);
    return;
  }
  for (const value of Object.values(mod)) {
    if (!isAction(value)) continue;
    const was = from.get(value.id);
    if (was !== undefined && all.get(value.id) !== value) {
      throw new Error(`Action "${value.id}" is defined twice: in ${was} and in ${file}`);
    }
    all.set(value.id, value);
    from.set(value.id, file);
  }
}

/** Every action the given files define, by id. */
export function buildRegistry(sources: Sources): ReadonlyMap<string, AnyAction> {
  const all = new Map<string, AnyAction>();
  const from = new Map<string, string>();
  for (const [file, mod] of Object.entries(sources)) addFrom(all, from, file, mod);
  return all;
}

/* Every actions file imports `@/actions`, which holds this registry, and the registry imports the files below: a loop.
   Whichever file loads first is still running when the registry loads, so its exports are not set yet. The registry
   therefore reads them on first use, never while modules load (cycle.test.ts tries every load order).
   Loaded with the app: the base set (shortcuts and navigation), and the calls' and notices' actions, which open a tab
   or the microphone and must do it inside the press that asked, before anything else is awaited.
   The glob stays inside `eager`: Vite turns it into an object of the files' namespaces, and in the build a file's
   namespace can be set after this module runs. Made at load, that object kept support/actions.ts unset and every page
   failed (v0.6.282); made at first use, each is set. */
const eager = (): Sources => ({
  '/src/actions/base.ts': base,
  ...import.meta.glob<Record<string, unknown>>(['/src/features/calls/actions.ts', '/src/features/notices/actions.ts'], { eager: true }),
});

/** The rest load with their own area, the first time one of their actions is asked for (owners.ts says which file). */
export const LAZY = import.meta.glob<Record<string, unknown>>([
  '/src/*/actions.ts',
  '/src/features/*/actions.ts',
  '!/src/features/calls/actions.ts',
  '!/src/features/notices/actions.ts',
]);

/** The files loaded with the app, by path: the generator leaves them out of owners.ts. */
export const EAGER_FILES: readonly string[] = ['/src/actions/base.ts', '/src/features/calls/actions.ts', '/src/features/notices/actions.ts'];

let held: { all: Map<string, AnyAction>; from: Map<string, string> } | null = null;
const state = () => {
  if (!held) {
    const all = new Map<string, AnyAction>();
    const from = new Map<string, string>();
    for (const [file, mod] of Object.entries(eager())) addFrom(all, from, file, mod);
    held = { all, from };
  }
  return held;
};
const all = () => state().all;

/** Every action loaded so far, by id. `loadAction` and `loadAllActions` bring in the rest. */
export const registry: ReadonlyMap<string, AnyAction> = {
  get: (id) => all().get(id),
  has: (id) => all().has(id),
  get size() {
    return all().size;
  },
  forEach: (fn, self) => all().forEach(fn, self),
  keys: () => all().keys(),
  values: () => all().values(),
  entries: () => all().entries(),
  [Symbol.iterator]: () => all()[Symbol.iterator](),
};

let version = 0;
const listeners = new Set<() => void>();

/** Bumps each time a file's actions come in, for a button waiting on its action (useAction). */
export const actionsVersion = (): number => version;
export function onActionsLoaded(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The LAZY file an action id lives in; undefined for an id no lazy file defines. */
export function ownerOf(id: string): string | undefined {
  const area = IDS[id] ?? AREAS[id.slice(0, id.indexOf('.'))];
  return area === undefined ? undefined : `/src/${area}/actions.ts`;
}

const loading = new Map<string, Promise<void>>();

/** Loads one file's actions into the registry, once. A failed load is tried again on the next ask. */
function loadFile(file: string): Promise<void> {
  const load = LAZY[file];
  if (!load) return Promise.resolve();
  let p = loading.get(file);
  if (!p) {
    p = load().then(
      (mod) => {
        const s = state();
        addFrom(s.all, s.from, file, mod);
        version++;
        for (const l of listeners) l();
      },
      (e: unknown) => {
        loading.delete(file);
        throw e;
      },
    );
    loading.set(file, p);
  }
  return p;
}

/** An action, loading its file first when it has not loaded yet; undefined when no file defines it. Rejects when its
    file fails to load (offline after a release). */
export async function loadAction(id: string): Promise<AnyAction | undefined> {
  const now = all().get(id);
  if (now) return now;
  const file = ownerOf(id);
  if (!file) return undefined;
  await loadFile(file);
  return all().get(id);
}

let every: { version: number; actions: ReadonlyMap<string, AnyAction> } | null = null;

/** Every action as the last `loadAllActions` left them, or null before one has finished: Search opened again draws
    its actions at once. */
export const allLoaded = (): ReadonlyMap<string, AnyAction> | null => every?.actions ?? null;

/** Every action, each file loaded once: what Search offers. The same map comes back while nothing more has loaded. A
    file that fails to load drops out quietly, and is tried again on the next call. */
export async function loadAllActions(): Promise<ReadonlyMap<string, AnyAction>> {
  await Promise.all(Object.keys(LAZY).map((file) => loadFile(file).catch(() => {})));
  if (every?.version !== version) every = { version, actions: new Map(all()) };
  return every.actions;
}

export interface CatalogEntry {
  id: string;
  title: string;
  kind: 'view' | 'change';
  input: JsonSchema;
}

/** What Tico may ask the screen to do: printed as `contracts/screen-actions.json`, which the server checks against. */
export function actionsCatalog(from: ReadonlyMap<string, AnyAction> = registry): CatalogEntry[] {
  return [...from.values()]
    .filter((a) => a.tico !== false)
    .map((a) => ({ id: a.id, title: a.title, kind: a.kind, input: inputJson(a.input) }))
    .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}
