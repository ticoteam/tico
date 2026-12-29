/** Tico itself. The store keeps it under the actor id `keeper` (backend/hubdb_core.py TICO_ACTOR; `bot:keeper` on older
    rows); a person only ever reads "Tico". This is the one place in web/ that knows the stored id (actors.test.ts). */
const TICO_IDS: ReadonlySet<string> = new Set(['keeper', 'bot:keeper']);

export const TICO_NAME = 'Tico';

/** Whether an actor id is Tico itself. */
export const isTico = (actor: string | null | undefined): boolean => !!actor && TICO_IDS.has(actor);

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** An actor's words for itself when nothing names it: Tico for Tico; an agent's slug in words ("release-owner" reads
    "Release owner"); an id is no name ("Agent"). */
export const agentWords = (actor: string): string => {
  if (isTico(actor)) return TICO_NAME;
  const rest = actor.replace(/^bot:/, '');
  return ID.test(rest) ? 'Agent' : rest.replace(/[-_]+/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
};

/** An actor nothing names: an agent's or Tico's words (`agentWords`), else `person` ("Person", "Someone"). */
export const unnamedWords = (actor: string, person: string): string =>
  isTico(actor) || actor.startsWith('bot:') ? agentWords(actor) : person;

/** An actor nothing names, where only its id is at hand: an agent's or Tico's words, or a person's id bare of its kind. */
export const idWords = (actor: string): string => unnamedWords(actor, actor.slice(actor.indexOf(':') + 1));
