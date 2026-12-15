import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Search } from '@/kit/Field';
import { SkeletonRows } from '@/kit/Skeleton';
import { ReadFault } from '@/pagekinds';
import { CopyLink, linkGroups, linkHas, linkWords } from './links';
import { useMe } from './parts';
import { linksQuery } from './queries';

/** Every booking link the team shares with guests, to copy in one press. Rules is there for who manages the link. */
export function ShareLinks({ open, onOpenChange, onRules }: { open: boolean; onOpenChange: (open: boolean) => void; onRules: (slug: string) => void }) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Share booking links" className="cal-share">
      {open && <Links onRules={onRules} />}
    </Dialog>
  );
}

function Links({ onRules }: { onRules: (slug: string) => void }) {
  const [q, setQ] = useState('');
  const me = useMe();
  const read = useQuery(linksQuery);
  const links = read.data?.links ?? [];
  const groups = linkGroups(
    links.filter((l) => linkHas(l, q)),
    me,
  );
  return (
    <>
      <Search label="Search people and links" placeholder="Search people and links" value={q} onValueChange={setQ} wide autoFocus />
      {read.isError ? (
        <ReadFault what="Booking links" reads={[read]} />
      ) : read.isPending ? (
        <SkeletonRows />
      ) : (
        <div className="cal-links">
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name}>
              <h3 className="cal-grp">{g.name}</h3>
              {g.links.map((l) => {
                const slug = l.slug;
                return (
                  <div key={l.id} className="cal-link">
                    <span className="cal-link-t">
                      <b>{l.title}</b>
                      <small>{[linkWords(l), l.hosts.length > 1 ? l.hosts.map((h) => h.name).join(', ') : ''].filter(Boolean).join(' / ')}</small>
                    </span>
                    {slug && (
                      <Button variant="quiet" className="btn-sm" aria-label={`Rules for ${l.title}`} onClick={() => onRules(slug)}>
                        Rules
                      </Button>
                    )}
                    {l.url ? (
                      <CopyLink url={l.url} name={l.title} />
                    ) : (
                      slug &&
                      l.can_edit && (
                        <Button className="btn-sm cal-copy" aria-label={`Add a link for ${l.title}`} onClick={() => onRules(slug)}>
                          Add link
                        </Button>
                      )
                    )}
                  </div>
                );
              })}
            </section>
          ))}
          {!groups.length && <p className="cal-zero">{links.length ? 'No links match' : 'No booking links yet'}</p>}
        </div>
      )}
    </>
  );
}
