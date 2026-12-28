import { useSuspenseQuery } from '@tanstack/react-query';
import { Table, Td, Th, Tr } from '@/kit/Table';
import { List } from '@/pagekinds';
import { ruleLinksQuery, type RuleLink } from './queries';
import './company.css';

/* Rules › Links (backend/rule_links.py): one table of the ways an agent's writes leave the company. A link is Enforced
   (email and proxied tools: refused and held writes were stopped) or Informed only (refused and held are what would
   have happened), with its last 30 days of checked writes. A Not covered path is not measured. */

const MODE: Record<RuleLink['mode'], string> = { enforced: 'Enforced', informed: 'Informed only', not_covered: 'Not covered' };

export function RuleLinks() {
  const links = useSuspenseQuery(ruleLinksQuery).data;
  return (
    <List
      title="Links"
      path="/rules/links"
      className="co"
      sections={
        // On a phone the counts scroll sideways inside the table; the page itself never does.
        <div className="rl-scroll" role="group" aria-label="Links, last 30 days" tabIndex={0}>
          <Table label="Links, last 30 days">
            <thead>
              <tr>
                <Th>Link</Th>
                <Th>Mode</Th>
                <Th num>Writes</Th>
                <Th num>Refused</Th>
                <Th num>Held</Th>
                <Th num>Unchecked</Th>
              </tr>
            </thead>
            <tbody>
              {links.map((l) => (
                <LinkRow key={l.id} link={l} />
              ))}
            </tbody>
          </Table>
        </div>
      }
    />
  );
}

function LinkRow({ link }: { link: RuleLink }) {
  const c = link.counts;
  const n = (v: number | undefined) => (v === undefined ? '' : String(v));
  return (
    <Tr kind={c ? undefined : 'quiet'}>
      <td className="t-name" data-target={`link:${link.id}`}>
        {link.name}
      </td>
      <td className="t-words">{MODE[link.mode]}</td>
      <Td num zero={c ? c.passed + c.refused + c.held + c.unchecked === 0 : false}>
        {n(c ? c.passed + c.refused + c.held + c.unchecked : undefined)}
      </Td>
      <Td num zero={c?.refused === 0}>
        {n(c?.refused)}
      </Td>
      <Td num zero={c?.held === 0}>
        {n(c?.held)}
      </Td>
      <Td num zero={c?.unchecked === 0}>
        {n(c?.unchecked)}
      </Td>
    </Tr>
  );
}
