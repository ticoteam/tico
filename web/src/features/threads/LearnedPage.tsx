import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useState } from 'react';
import { configQuery } from '@/data';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field, Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem } from '@/kit/Menu';
import { List, Section } from '@/pagekinds';
import { Dot } from '@/tico/dot';
import { Face, press, useMe } from './people';
import { learnedQuery, type LearnedEntry } from './queries';
import './threads.css';

const MAX = 280;
const has = (text: string, q: string) => !q || text.toLowerCase().includes(q.toLowerCase());

/**
 * Learned: what Tico keeps about the person (and, for the owner, about the company), one sentence a line. The face on a
 * line is who it came from: you, or Tico in a chat.
 */
export function LearnedPage() {
  const d = useSuspenseQuery(learnedQuery).data;
  const companyName = useQuery(configQuery).data?.company_name || 'About the company';
  const [words, setWords] = useState('');
  const [editing, setEditing] = useState<LearnedEntry | null>(null);
  const [deleting, setDeleting] = useState<LearnedEntry | null>(null);
  const q = words.trim();
  const personal = d.personal.filter((e) => has(e.text, q));
  const company = d.company;
  const companyRows = (company?.entries ?? []).filter((e) => has(e.text, q));
  const vision = company?.vision?.trim() && has(company.vision, q) ? company.vision.trim() : null;
  const goals = (company?.priorities ?? []).filter((g) => has(g.title, q));
  const nothing = !d.personal.length && !company?.entries.length && !vision && !goals.length;
  const chosen = (editing ?? deleting)?.id;
  const row = (e: LearnedEntry) => <Line key={e.id} e={e} on={e.id === chosen} onEdit={() => setEditing(e)} onDelete={() => setDeleting(e)} />;

  return (
    <>
    <List
      title="Learned"
      path="/learned"
      lead={<Dot still size={28} />}
      search={<Search label="Search" placeholder="Search" value={words} onValueChange={setWords} />}
      state={nothing ? 'empty' : 'ready'}
      empty={{ title: 'Nothing learned yet' }}
      className="lr-page"
      sections={
        <div className="lr-body">
          {(personal.length > 0 || !q) && (
            <div className="lr-sec">
              <Section name="About you" count={personal.length}>
                {personal.map(row)}
              </Section>
            </div>
          )}
          {company && (companyRows.length > 0 || vision || goals.length > 0 || !q) && (
            <div className="lr-sec">
              <Section name={companyName} count={companyRows.length + (vision ? 1 : 0) + goals.length}>
                {companyRows.map(row)}
                {vision && <LinkLine text={vision} />}
                {goals.map((g) => (
                  <LinkLine key={g.id} text={g.title} goal />
                ))}
              </Section>
            </div>
          )}
        </div>
      }
    />
    {editing && <EditLine e={editing} onClose={() => setEditing(null)} />}
    {deleting && <DeleteLine e={deleting} onClose={() => setDeleting(null)} />}
    </>
  );
}

function Line({ e, on, onEdit, onDelete }: { e: LearnedEntry; on: boolean; onEdit: () => void; onDelete: () => void }) {
  const me = useMe();
  return (
    <div className={on ? 'lr-row is-on' : 'lr-row'} data-target={`learned:${e.id}`}>
      <span className="lr-text">{e.text}</span>
      {e.taught_in_chat || !me ? <Dot still size={22} /> : <Face actor={me} />}
      <Ago at={e.updated_at ?? e.created_at} className="row-age" />
      <span className="lr-more">
        <Menu trigger={<IconButton icon="more" label="More" size="sm" />}>
          <MenuItem label="Edit" icon="edit" onSelect={onEdit} />
          <MenuItem label="Delete" icon="close" onSelect={onDelete} />
        </Menu>
      </span>
    </div>
  );
}

/** A line the company layer takes from elsewhere: the strategy's vision, a live company goal. */
function LinkLine({ text, goal = false }: { text: string; goal?: boolean }) {
  const label = goal ? 'Goals' : 'Strategy';
  const inner = (
    <>
      <span className="lr-text">{text}</span>
      <span className="tl-kind">
        <Icon name="link" />
      </span>
      <span className="row-age">{label}</span>
      <span />
    </>
  );
  return goal ? (
    <Link className="lr-row" to="/alignment" title="Open Alignment">
      {inner}
    </Link>
  ) : (
    <Link className="lr-row" to="/company/strategy" title="Open Strategy">
      {inner}
    </Link>
  );
}

function EditLine({ e, onClose }: { e: LearnedEntry; onClose: () => void }) {
  const [text, setText] = useState(e.text);
  const [busy, setBusy] = useState(false);
  const words = text.trim();
  const save = async () => {
    setBusy(true);
    const ok = await press('learned.edit', { entry: e.id, text: words });
    setBusy(false);
    if (ok) onClose();
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && onClose()}
      title="Edit line"
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!words || words.length > MAX || words === e.text} onClick={() => save()}>
            Save
          </Button>
        </>
      }
    >
      <Field label="Line" labelHidden area value={text} onValueChange={setText} error={words.length > MAX ? 'Too long' : undefined} autoFocus />
    </Dialog>
  );
}

function DeleteLine({ e, onClose }: { e: LearnedEntry; onClose: () => void }) {
  return (
    <Dialog
      open
      alert
      onOpenChange={(open) => !open && onClose()}
      title="Delete this line?"
      description="Tico stops using it from the next reply."
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button
            variant="primary"
            onClick={() => {
              onClose();
              void press('learned.forget', { entry: e.id });
            }}
          >
            Delete
          </Button>
        </>
      }
    />
  );
}
