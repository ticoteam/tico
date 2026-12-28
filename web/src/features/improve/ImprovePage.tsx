import { useSuspenseQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useId, useMemo, useState } from 'react';
import { refusal, registry } from '@/actions';
import { runIn } from '@/actions/run';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { toast } from '@/kit/Toast';
import { List } from '@/pagekinds';
import { changeRows, historyOf, itemNode, keyOf, objectWords } from './model';
import { improveQuery, type ImproveItem } from './queries';
import './improve.css';

/* Changes (the address stays /improve): what was applied to how the company runs and what was undone since, newest
   first. Each is one title row with where it applied and when; opening it shows the change in words and, while it
   stands, Undo. Proposals are decided as briefs in Needs you, not here. */

export function ImprovePage() {
  const graph = useSuspenseQuery(improveQuery).data;
  const names = useMemo(() => new Map(graph.nodes.map((n) => [keyOf(n), n.name])), [graph.nodes]);
  const items = useMemo(() => historyOf(graph.items), [graph.items]);
  return (
    <List
      className="imp"
      title="Changes"
      path="/improve"
      sections={
        items.length ? (
          <section className="imp-list" aria-label="Changes">
            {items.map((i) => (
              <Change key={i.id} item={i} where={names.get(itemNode(i))} canUndo={graph.can_decide} />
            ))}
          </section>
        ) : (
          <Empty title="No changes yet" />
        )
      }
    />
  );
}

function Change({ item, where, canUndo }: { item: ImproveItem; where?: string; canUndo: boolean }) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const id = useId();
  const undone = item.status === 'undone';
  const undo = async () => {
    const r = await runIn(registry, 'improve.decide', { item: item.id, do: 'undo' }, 'click', router);
    if (!r.ok) toast(refusal(r, "Couldn't undo"));
  };
  return (
    <article className={undone ? 'imp-item is-undone' : 'imp-item'} aria-label={item.title} data-target={`improve-item:${item.id}`}>
      <button type="button" className="row imp-row" title={item.title} aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        <span className="row-title">{item.title}</span>
        {undone && <span className="imp-undone">Undone</span>}
        <span className="imp-where">{where}</span>
        <Ago at={item.decided_at ?? item.created_at} className="row-age" />
      </button>
      {open && (
        <div className="imp-open" id={id}>
          <dl className="imp-change" aria-label="The change">
            {changeRows(item.diff.before, item.diff.after, objectWords(item.object)).map((r) => (
              <div key={r.key} className="imp-kv">
                <dt>{r.label}</dt>
                <dd>
                  {r.before !== '—' && (
                    <>
                      <span className="sr-only">was </span>
                      <span className="imp-was">{r.before}</span>
                      <span className="imp-arrow" aria-hidden="true">
                        →
                      </span>
                      <span className="sr-only">, now </span>
                    </>
                  )}
                  <span className="imp-now">{r.after}</span>
                </dd>
              </div>
            ))}
          </dl>
          {canUndo && item.status === 'applied' && <Button onClick={() => void undo()}>Undo</Button>}
        </div>
      )}
    </article>
  );
}
