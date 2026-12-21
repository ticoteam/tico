import { expect, it } from 'vitest';
import { below, filtered, forest, health, type Objective } from './model';
const people = [
  { id: 'a', name: 'Maya', human: true },
  { id: 'b', name: 'Payments', human: false, parent: 'a' },
  { id: 'c', name: 'Costs', human: false, parent: 'b' },
];
const goals: Objective[] = [
  { id: '1', title: 'Lower costs', owner: 'a', status: 'green' },
  { id: '2', title: 'Save on compute', owner: 'c', status: 'red', parent: '1' },
  { id: '3', title: 'Faster checkout', owner: 'b', status: 'yellow' },
  { id: '4', title: 'New goal', owner: 'a', status: 'gray' },
];
it('separates a manager’s own check-ins from the colours of their direct reports', () => {
  const org = forest(people, goals, false);
  expect(org.roots[0]?.status).toBe('gray');
  expect(org.roots[0]?.children[0]?.status).toBe('yellow');
  expect(health([])).toBe('gray');
  expect(health(goals)).toBe('red');
  expect(filtered(org.roots, 'compute', false, true).map((node) => node.id)).toEqual(['c']);
});
it('links through goals independently of the reporting line, leaving unattached goals accessible', () => {
  const { roots, nodes } = forest(people, goals, true);
  expect(roots.map((r) => r.id)).toEqual(['1', '3', '4']);
  expect(nodes.get('1')?.children[0]?.person?.name).toBe('Costs');
  expect(filtered(roots, 'compute', true)[0]?.children[0]?.id).toBe('2');
});
it('never drops a teammate in an incomplete or cyclic directory', () => {
  const tree = forest([{ ...people[0]!, parent: 'b' }, people[1]!, { ...people[2]!, parent: 'gone' }], [], false);
  expect(tree.roots).toHaveLength(2);
  expect(filtered(tree.roots, 'payments', false)).toHaveLength(1);
});

it('keeps the company goal first and finds a recorded owner outside the directory', () => {
  const { roots } = forest(
    people,
    [
      { id: 'x', title: 'Billing', owner: 'old', ownerName: 'Former lead', status: 'gray' },
      { id: 'y', title: 'Grow', owner: 'company', status: 'green' },
    ],
    true,
  );
  expect(roots.map((n) => n.id)).toEqual(['y', 'x']);
  expect(filtered(roots, 'former lead', false)[0]?.id).toBe('x');
});

it('narrows to my reports, direct reports, humans or bots', () => {
  const org = forest(people, goals, false);
  const under = below(people, 'a');
  expect([...under.direct]).toEqual(['b']);
  expect([...under.all].sort()).toEqual(['b', 'c']);
  const flat = (keep: Parameters<typeof filtered>[4]) => filtered(org.roots, '', false, true, keep).map((n) => n.id);
  expect(flat((n) => under.all.has(n.person?.id ?? ''))).toEqual(['b', 'c']);
  expect(flat((n) => under.direct.has(n.person?.id ?? ''))).toEqual(['b']);
  expect(flat((n) => !!n.person?.human)).toEqual(['a']);
  expect(filtered(org.roots, '', false, false, (n) => n.id === 'c')[0]?.children[0]?.children[0]?.id).toBe('c');
  const byGoal = forest(people, goals, true);
  expect(filtered(byGoal.roots, '', false, true, (n) => n.person?.human === false).map((n) => n.id)).toEqual(['2', '3']);
  expect(below([{ ...people[0]!, parent: 'c' }, people[1]!, people[2]!], 'a').all.has('a')).toBe(false);
});
