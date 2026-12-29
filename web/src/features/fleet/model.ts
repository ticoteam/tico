export type Health = 'green' | 'yellow' | 'red' | 'gray';
export type Person = {
  id: string;
  name: string;
  human: boolean;
  parent?: string;
  team?: string;
  slug?: string;
  update?: string;
  working?: boolean;
  paused?: boolean;
  /** The teammate's own colour, as everywhere else in the app. */
  hue?: number;
};
export type Objective = {
  id: string;
  title: string;
  owner: string;
  ownerName?: string;
  note?: string;
  parent?: string;
  status: Health;
};
export type Branch = {
  id: string;
  title: string;
  person?: Person;
  objectives: Objective[];
  children: Branch[];
  parent?: Branch;
  status: Health;
};

export const labels = { green: 'On track', yellow: 'At risk', red: 'Off track', gray: 'No check-in' };
export const warned = (s: Health) => s === 'red' || s === 'yellow';
export function health(items: Objective[]): Health {
  if (!items.length) return 'gray';
  return (['red', 'yellow', 'gray', 'green'] as const).find((s) => items.some((g) => g.status === s)) ?? 'gray';
}

// A manager's colour is for their own goals. A report's colour is never inherited by the manager.
export function forest(people: Person[], goals: Objective[], byGoal: boolean) {
  const owners = new Map(people.map((a) => [a.id, a]));
  const owned = new Map<string, Objective[]>();
  for (const g of goals) {
    const list = owned.get(g.owner) ?? [];
    list.push(g);
    owned.set(g.owner, list);
  }
  const nodes = new Map<string, Branch>();
  const roots: Branch[] = [];
  const parents = new Map<string, string | undefined>();
  if (byGoal) {
    for (const g of goals) {
      nodes.set(g.id, { id: g.id, title: g.title, person: owners.get(g.owner), objectives: [g], status: g.status, children: [] });
      parents.set(g.id, g.parent);
    }
  } else {
    for (const a of people) {
      const objectives = owned.get(a.id) ?? [];
      nodes.set(a.id, { id: a.id, title: a.name, person: a, objectives, status: health(objectives), children: [] });
      parents.set(a.id, a.parent);
    }
  }
  // Keep disconnected and unlinked branches reachable. Break a cycle at the edge that closes it.
  for (const node of nodes.values()) {
    const parent = nodes.get(parents.get(node.id) ?? '');
    let ancestor = parent;
    while (ancestor && ancestor !== node) ancestor = ancestor.parent;
    if (!parent || ancestor === node) roots.push(node);
    else {
      node.parent = parent;
      parent.children.push(node);
    }
  }
  if (byGoal) roots.sort((a, b) => Number(b.objectives[0]?.owner === 'company') - Number(a.objectives[0]?.owner === 'company'));
  return { roots, nodes };
}

export function filtered(roots: Branch[], words: string, attention: boolean, flat = false): Branch[] {
  const q = words.trim().toLowerCase();
  if (!q && !attention) return roots;
  const visit = (node: Branch): Branch[] => {
    const { person: a, objectives } = node;
    const hit = [node.title, a?.name, a?.team, a?.update, ...objectives.flatMap((g) => [g.title, g.ownerName])].some((s) =>
      s?.toLowerCase().includes(q),
    );
    if (flat) return [...(hit && (!attention || warned(node.status)) ? [node] : []), ...node.children.flatMap(visit)];
    const children = hit && !attention ? node.children : node.children.flatMap(visit);
    return (hit && (!attention || warned(node.status))) || children.length ? [{ ...node, children }] : [];
  };
  return roots.flatMap(visit);
}
