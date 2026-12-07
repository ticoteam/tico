import { defined, type SearchProvider } from './define';

export { defineSearch, type Lead, type SearchHit, type SearchProvider } from './define';

export function collectProviders(sources: Record<string, Record<string, unknown>>): SearchProvider[] {
  const out: SearchProvider[] = [];
  for (const mod of Object.values(sources))
    for (const v of Object.values(mod)) if (typeof v === 'object' && v !== null && defined.has(v)) out.push(v as SearchProvider);
  return out.sort((a, b) => a.order - b.order);
}

// People (the one directory) and the menu's pages are light: ready the moment search opens.
const near = import.meta.glob<Record<string, unknown>>(['/src/search/people.ts', '/src/search/pages.ts'], { eager: true });
// Each feature's search.ts brings its queries along, so they load the first time search opens, not with the app.
export const far = import.meta.glob<Record<string, unknown>>('/src/features/*/search.ts');

/** The providers on hand now: people and pages until the features' have loaded, then all of them. */
export let providers: SearchProvider[] = collectProviders(near);

const loading = new Map<string, Promise<Record<string, unknown>>>();
const mods = new Map<string, Record<string, unknown>>();
let all: Promise<SearchProvider[]> | undefined;
/** The features' providers are in `providers`: until then a search has not asked them (Tasks among them). */
export let loaded = false;

function loadFile(file: string, load: () => Promise<Record<string, unknown>>): Promise<boolean> {
  let p = loading.get(file);
  if (!p) {
    p = load().then(
      (mod) => {
        mods.set(file, mod);
        return mod;
      },
      (e: unknown) => {
        loading.delete(file);
        throw e;
      },
    );
    loading.set(file, p);
  }
  return p.then(
    () => true,
    () => false,
  );
}

/** Every provider, each feature loaded once and kept. A feature that fails to load retries on the next call. */
export function loadProviders(): Promise<SearchProvider[]> {
  all ??= Promise.all(Object.entries(far).map(([file, load]) => loadFile(file, load))).then((results) => {
    providers = collectProviders({ ...near, ...Object.fromEntries(mods) });
    loaded = results.every(Boolean);
    if (!loaded) all = undefined;
    return providers;
  });
  return all;
}
