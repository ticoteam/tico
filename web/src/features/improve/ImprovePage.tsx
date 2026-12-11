import { useSuspenseQuery } from '@tanstack/react-query';
import { useNavigate, useRouter } from '@tanstack/react-router';
import { useCallback, useId, useMemo, useState, type CSSProperties } from 'react';
import { refusal, registry } from '@/actions';
import { runIn } from '@/actions/run';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Segmented } from '@/kit/Segmented';
import { toast } from '@/kit/Toast';
import { List } from '@/pagekinds';
import { changeRows, chartRows, itemLabel, itemNode, itemsOf, keyOf, objectWords, queueOf, statusWord, type ChartRow, type QueueShow } from './model';
import { improveQuery, type Decision, type ImproveItem } from './queries';
import type { ImproveSearch } from './routing';
import './improve.css';

/* Suggestions (the address stays /improve): the changes proposed for the company, its pipelines, stages and agents.
   First a list: each suggestion as a card with where it applies, its why, its sources, its change on demand (each field
   that changes, as it was and as it becomes), and Accept, Dismiss or Undo; Waiting, Applied and All filter it. Then
   By area, the same suggestions on a quiet blueprint
   (Company, its shared pipelines, their stages and agents, and the agents no stage names under a quiet group), each
   part with a suggestion waiting marked amber and opening its inspector in place. */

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

type View = 'queue' | 'chart';

const VIEWS: readonly { value: View; label: string }[] = [
  { value: 'queue', label: 'List' },
  { value: 'chart', label: 'By area' },
];

export function ImprovePage({ search }: { search: ImproveSearch }) {
  const press = usePress();
  const navigate = useNavigate();
  const graph = useSuspenseQuery(improveQuery).data;
  const rows = useMemo(() => chartRows(graph.nodes, graph.items), [graph]);
  const names = useMemo(() => new Map(graph.nodes.map((n) => [keyOf(n), n.name])), [graph]);
  // an old link to a node opens the chart it is drawn on
  const view: View = search.view ?? (search.node ? 'chart' : 'queue');
  const show: QueueShow = search.show ?? 'pending';
  const applied = graph.items.filter((i) => i.status === 'applied').length;
  const queue = useMemo(() => queueOf(graph.items, show), [graph.items, show]);

  const set = (patch: Partial<ImproveSearch>) =>
    void navigate({ to: '/improve', search: { ...search, queue: undefined, ...patch } as ImproveSearch, replace: true });
  const open = (node: string | undefined) => void press('improve.open', { node });

  const filters: readonly { value: QueueShow; label: string; n?: number }[] = [
    { value: 'pending', label: 'Waiting', n: graph.pending },
    { value: 'applied', label: 'Applied', n: applied },
    { value: 'all', label: 'All' },
  ];

  return (
    <List
      className="imp"
      title="Suggestions"
      path="/improve"
      after={<Segmented label="View" className="imp-views" options={VIEWS} value={view} onValueChange={(v) => set({ view: v })} />}
      sections={
        view === 'queue' ? (
          <section className="imp-queue" aria-label="List" data-target="panel:improve-queue">
            <div className="imp-filters" role="group" aria-label="Status">
              {filters.map((f) => (
                <button
                  key={f.value}
                  type="button"
                  className={show === f.value ? 'imp-filter is-on' : 'imp-filter'}
                  aria-pressed={show === f.value}
                  onClick={() => set({ show: f.value === 'pending' ? undefined : f.value })}
                >
                  {f.label}
                  {f.n !== undefined && (
                    <>
                      {' '}
                      <span className="imp-filter-n">{f.n}</span>
                    </>
                  )}
                </button>
              ))}
            </div>
            {queue.length ? (
              <div className="imp-cards">
                {queue.map((i) => (
                  <Item key={i.id} item={i} where={names.get(itemNode(i))} canDecide={graph.can_decide} />
                ))}
              </div>
            ) : (
              <Empty title={show === 'pending' ? 'Nothing to review' : show === 'applied' ? 'Nothing applied yet' : 'No suggestions yet'} />
            )}
          </section>
        ) : (
          <section className="imp-chart" aria-label="By area">
            {rows.map((r) => (
              <Node
                key={r.at}
                r={r}
                open={search.node === r.key}
                items={search.node === r.key ? itemsOf(graph.items, r.key) : []}
                canDecide={graph.can_decide}
                onOpen={() => open(search.node === r.key ? undefined : r.key)}
              />
            ))}
            {rows.length <= 1 && <p className="imp-none">No shared pipelines yet: suggestions for the company show on Company.</p>}
          </section>
        )
      }
    />
  );
}

/** A chart node's kind as a label: a bot is an Agent, a group needs none. */
const kindWords = (kind: string) => (kind === 'group' ? '' : kind === 'bot' ? 'Agent' : kind.charAt(0).toUpperCase() + kind.slice(1).replace(/_/g, ' '));

function Node({ r, open, items, canDecide, onOpen }: { r: ChartRow; open: boolean; items: ImproveItem[]; canDecide: boolean; onOpen: () => void }) {
  const cls = ['imp-row', r.pending ? 'is-pending' : '', r.quiet ? 'is-quiet' : '', open ? 'is-open' : ''].filter(Boolean).join(' ');
  return (
    <div className={cls} style={{ '--d': r.depth } as CSSProperties} data-target={`improve-node:${r.key}`}>
      <button type="button" className="imp-node" aria-expanded={open} onClick={onOpen}>
        <span className="imp-kind">{kindWords(r.node.kind)}</span>
        <span className="imp-name">{r.node.name}</span>
        {r.pending > 0 && <span className="imp-pill">{r.pending} waiting</span>}
        {r.applied > 0 && <span className="imp-applied">{r.applied} applied</span>}
      </button>
      {open && (
        <div className="imp-inspect">
          {items.length ? items.map((i) => <Item key={i.id} item={i} canDecide={canDecide} />) : <p className="imp-none">No suggestions here</p>}
        </div>
      )}
    </div>
  );
}

/** One suggestion: its state and where it applies, what it does and why, its sources, its change on demand, and the
    decision. */
function Item({ item, where, canDecide }: { item: ImproveItem; where?: string; canDecide: boolean }) {
  const press = usePress();
  const [diff, setDiff] = useState(false);
  const diffId = useId();
  const decide = (d: Decision) => press('improve.decide', { item: item.id, do: d });
  return (
    <article className={`imp-card is-${item.status}`} data-target={`improve-item:${item.id}`} aria-label={item.title}>
      <div className="imp-meta">
        <span className={`imp-status is-${item.status}`}>{statusWord(item.status)}</span>
        {where && <span className="imp-where">{where}</span>}
        <span className="imp-what">{itemLabel(item)}</span>
        {item.status !== 'pending' && item.decided_at && <Ago at={item.decided_at} className="imp-at" />}
      </div>
      <h3 className="imp-title">{item.title}</h3>
      {item.why && <p className="imp-why">{item.why}</p>}
      {item.sources.length > 0 && (
        <ul className="imp-sources" aria-label="Sources">
          {item.sources.map((s) => (
            <li key={s.ref}>{s.hidden ? <span className="imp-hidden">A source you cannot read</span> : <span title={s.excerpt ?? ''}>{s.title}</span>}</li>
          ))}
        </ul>
      )}
      {diff && (
        <dl className="imp-change" id={diffId} aria-label="The change">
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
                  </>
                )}
                {r.before !== '—' && <span className="sr-only">, now </span>}
                <span className="imp-now">{r.after}</span>
              </dd>
            </div>
          ))}
        </dl>
      )}
      <footer className="imp-foot">
        <Button variant="quiet" aria-expanded={diff} aria-controls={diffId} onClick={() => setDiff(!diff)}>
          {diff ? 'Hide change' : 'See change'}
        </Button>
        <span className="grow" />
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

