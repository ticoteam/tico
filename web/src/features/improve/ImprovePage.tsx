import { useSuspenseQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useCallback, useMemo, useState, type CSSProperties } from 'react';
import { refusal, registry } from '@/actions';
import { runIn } from '@/actions/run';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { List, SidePanel } from '@/pagekinds';
import { chartRows, itemLabel, itemsOf, type ChartRow } from './model';
import { improveQuery, type Decision, type ImproveItem } from './queries';
import type { ImproveSearch } from './routing';
import './improve.css';

/* Improve: the org chart as a quiet blueprint (Company, its shared pipelines, their stages and bots, and the bots no
   stage names under a quiet Bots group), with each part that has a change waiting marked amber. A node opens its
   inspector in place: each change with its why, its sources (only those the viewer may read), its diff, and Accept,
   Dismiss or Undo. `N changes` at the top right lists everything waiting. */

function usePress() {
  const router = useRouter();
  return useCallback(
    async (id: string, input: unknown): Promise<boolean> => {
      const r = await runIn(registry, id, input, 'click', router);
      if (!r.ok) toast(refusal(r, "Couldn't save"));
      return r.ok;
    },
    [router],
  );
}

export function ImprovePage({ search }: { search: ImproveSearch }) {
  const press = usePress();
  const graph = useSuspenseQuery(improveQuery).data;
  const rows = useMemo(() => chartRows(graph.nodes, graph.items), [graph]);
  const open = (input: { node?: string; queue?: boolean }) => void press('improve.open', input);
  return (
    <List
      className="imp"
      title="Improve"
      path="/improve"
      actions={
        graph.pending > 0 && (
          <button type="button" className="pill imp-queue" data-target="panel:improve-queue" aria-pressed={!!search.queue} onClick={() => open({ node: search.node, queue: !search.queue })}>
            <b>{graph.pending}</b> {graph.pending === 1 ? 'change' : 'changes'}
          </button>
        )
      }
      sections={
        <section className="imp-chart" aria-label="Org chart">
          {rows.map((r) => (
            <Node key={r.at} r={r} open={search.node === r.key} items={search.node === r.key ? itemsOf(graph.items, r.key) : []} canDecide={graph.can_decide} onOpen={() => open({ node: search.node === r.key ? undefined : r.key, queue: search.queue })} />
          ))}
          {rows.length <= 1 && <p className="imp-none">No shared pipelines yet: changes for the company show on Company.</p>}
        </section>
      }
      panel={
        search.queue ? (
          <SidePanel title="Changes" count={graph.pending || undefined} target="panel:improve-queue" onClose={() => open({ node: search.node })} className="imp-drawer">
            {graph.items.filter((i) => i.status === 'pending').map((i) => (
              <Item key={i.id} item={i} canDecide={graph.can_decide} />
            ))}
            {!graph.pending && <p className="imp-none">Nothing waits</p>}
          </SidePanel>
        ) : null
      }
    />
  );
}

function Node({ r, open, items, canDecide, onOpen }: { r: ChartRow; open: boolean; items: ImproveItem[]; canDecide: boolean; onOpen: () => void }) {
  const cls = ['imp-row', r.pending ? 'is-pending' : '', r.quiet ? 'is-quiet' : '', open ? 'is-open' : ''].filter(Boolean).join(' ');
  return (
    <div className={cls} style={{ '--d': r.depth } as CSSProperties} data-target={`improve-node:${r.key}`}>
      <button type="button" className="imp-node" aria-expanded={open} onClick={onOpen}>
        <span className="imp-kind">{r.node.kind === 'group' ? '' : r.node.kind}</span>
        <span className="imp-name">{r.node.name}</span>
        {r.pending > 0 && <span className="imp-pill">{r.pending} waiting</span>}
        {r.applied > 0 && <span className="imp-applied">{r.applied} applied</span>}
      </button>
      {open && (
        <div className="imp-inspect">
          {items.length ? items.map((i) => <Item key={i.id} item={i} canDecide={canDecide} />) : <p className="imp-none">No changes here</p>}
        </div>
      )}
    </div>
  );
}

function Item({ item, canDecide }: { item: ImproveItem; canDecide: boolean }) {
  const press = usePress();
  const [diff, setDiff] = useState(false);
  const decide = (d: Decision) => press('improve.decide', { item: item.id, do: d });
  return (
    <article className={`imp-item is-${item.status}`} data-target={`improve-item:${item.id}`}>
      <header>
        <span className="imp-what">{itemLabel(item)}</span>
        <b className="imp-title">{item.title}</b>
        {item.status !== 'pending' && (
          <span className="imp-status">
            {item.status}
            {item.decided_at ? (
              <>
                {' '}
                <Ago at={item.decided_at} />
              </>
            ) : null}
          </span>
        )}
      </header>
      {item.why && <p className="imp-why">{item.why}</p>}
      {item.sources.length > 0 && (
        <ul className="imp-sources">
          {item.sources.map((s) => (
            <li key={s.ref}>{s.hidden ? <span className="imp-hidden">A source you cannot read</span> : <span title={s.excerpt ?? ''}>{s.title}</span>}</li>
          ))}
        </ul>
      )}
      {diff && (
        <div className="imp-diff">
          <pre className="imp-before" aria-label="Before">{show(item.diff.before)}</pre>
          <pre className="imp-after" aria-label="After">{show(item.diff.after)}</pre>
        </div>
      )}
      <footer>
        <Button variant="quiet" onClick={() => setDiff(!diff)} aria-pressed={diff}>
          Diff
        </Button>
        {canDecide && item.status === 'pending' && (
          <>
            <Button onClick={() => decide('dismiss')}>Dismiss</Button>
            <Button variant="primary" onClick={() => decide('accept')}>
              Accept
            </Button>
          </>
        )}
        {canDecide && item.status === 'applied' && <Button onClick={() => decide('undo')}>Undo</Button>}
      </footer>
    </article>
  );
}

const show = (v: unknown) => (v === null || v === undefined ? '—' : typeof v === 'string' ? v : JSON.stringify(v, null, 2));
