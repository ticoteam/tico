import { useState } from 'react';
import { useAction } from '@/actions';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import type { ToolRow } from './queries';

/* "What tools do you use?": names only, so Tools can list them as not connected and Tico knows what the company works
   in. Nothing here signs in, asks for a key or connects: that is Tools' own Connect, later. */

type One = 'chat' | 'tasks' | 'crm';
interface Pick {
  id: string;
  name: string;
}

const NONE = 'none';
const MAX_PICKS = 12;
const MAX_NAME = 40;
const KEYLIKE = 'Names only, no keys';

const ONE: readonly { row: One; label: string; picks: readonly Pick[]; none: boolean }[] = [
  {
    row: 'chat',
    label: 'Team chat',
    picks: [
      { id: 'slack', name: 'Slack' },
      { id: 'teams', name: 'Microsoft Teams' },
    ],
    none: true,
  },
  {
    row: 'tasks',
    label: 'Tasks',
    picks: [
      { id: 'tico', name: 'Tico' },
      { id: 'linear', name: 'Linear' },
      { id: 'jira', name: 'Jira' },
      { id: 'asana', name: 'Asana' },
    ],
    none: false,
  },
  {
    row: 'crm',
    label: 'CRM',
    picks: [
      { id: 'hubspot', name: 'HubSpot' },
      { id: 'pipedrive', name: 'Pipedrive' },
      { id: 'attio', name: 'Attio' },
    ],
    none: true,
  },
];

const ALSO: readonly Pick[] = [
  { id: 'google-calendar', name: 'Google Calendar' },
  { id: 'google-drive', name: 'Google Drive' },
  { id: 'notion', name: 'Notion' },
];

/** The names typed under Other: comma separated, each once. */
const othersIn = (text: string) => [...new Set(text.split(',').map((n) => n.trim()).filter(Boolean))];

/** The limit the names pass, if any. Read only after the server's answer: it alone knows a key, and a key longer than a
    name is refused as a key. */
const over = (named: readonly Pick[]) =>
  named.some((n) => n.name.length > MAX_NAME)
    ? `A name is at most ${MAX_NAME} characters`
    : named.length > MAX_PICKS
      ? `At most ${MAX_PICKS} tools`
      : null;

function Chip({ name, on, onPress }: { name: string; on: boolean; onPress: () => void }) {
  return (
    <Button variant="quiet" className={on ? 'setup-pick is-on' : 'setup-pick'} aria-pressed={on} onClick={onPress}>
      {name}
    </Button>
  );
}

/** One pick (or None) for chat, tasks and the CRM, any of the rest, and names of its own; Done or Skip. */
export function ToolsPick({ failed }: { failed: string }) {
  // '' is unanswered, NONE is None pressed: either way nothing of that row is sent.
  const [one, setOne] = useState<Record<One, string>>({ chat: '', tasks: '', crm: '' });
  const [also, setAlso] = useState<readonly string[]>([]);
  const [other, setOther] = useState('');
  const [error, setError] = useState<string | null>(null);
  const save = useAction('setup.tools');

  const toggle = (row: One, id: string) => setOne((was) => ({ ...was, [row]: was[row] === id ? '' : id }));
  const named = [
    ...ONE.flatMap(({ row, picks }) => picks.filter((p) => p.id === one[row]).map((p) => ({ ...p, row }))),
    ...ALSO.filter((p) => also.includes(p.id)).map((p) => ({ ...p, row: 'also' as const })),
    ...othersIn(other).map((name) => ({ id: '', name, row: 'other' as const })),
  ] satisfies { id: string; name: string; row: ToolRow }[];

  const send = async (skip: boolean) => {
    setError(null);
    const r = await save.run({ named: skip ? [] : named, skip });
    // Nothing is kept on a refusal: the card stays for another go.
    if (!r.ok) setError(r.error === 'looks_like_key' ? KEYLIKE : (over(skip ? [] : named) ?? failed));
  };

  return (
    <div className="setup-card kcard setup-tools">
      {ONE.map(({ row, label, picks, none }) => (
        <div className="setup-pickrow" role="group" aria-label={label} key={row}>
          <span className="setup-sub">{label}</span>
          {picks.map((p) => (
            <Chip key={p.id} name={p.name} on={one[row] === p.id} onPress={() => toggle(row, p.id)} />
          ))}
          {none && <Chip name="None" on={one[row] === NONE} onPress={() => toggle(row, NONE)} />}
        </div>
      ))}
      <div className="setup-pickrow" role="group" aria-label="Also">
        <span className="setup-sub">Also</span>
        {ALSO.map((p) => (
          <Chip
            key={p.id}
            name={p.name}
            on={also.includes(p.id)}
            onPress={() => setAlso((was) => (was.includes(p.id) ? was.filter((x) => x !== p.id) : [...was, p.id]))}
          />
        ))}
      </div>
      <Field label="Other" placeholder="Tool names, comma separated" value={other} onValueChange={setOther} autoComplete="off" wide />
      {error && (
        <span className="f-err" role="alert">
          {error}
        </span>
      )}
      <div className="setup-acts">
        <Button onClick={() => void send(true)} disabled={save.pending}>
          Skip
        </Button>
        <Button variant="primary" busy={save.pending} onClick={() => void send(false)}>
          Done
        </Button>
      </div>
    </div>
  );
}
