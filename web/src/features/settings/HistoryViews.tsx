import { useQueries } from '@tanstack/react-query';
import { useState } from 'react';
import { run } from '@/actions/run';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Segmented } from '@/kit/Segmented';
import { VirtualList } from '@/kit/VirtualList';
import { fmtDate } from '@/lib';
import { newAddressFor } from '@/oldAddress/map';
import { RowFace, useFaces } from './parts';
import { historyPage, type HistoryItem } from './queries';

/* Settings › History (t-settings-history): one list, newest first, Everyone | People | Agents (in the address as
   ?who=), the next page read when the list reaches its end. The first page is the page's read: its loading, fault
   and no access are the page's. */

export type HistoryWho = 'people' | 'agents';

const KIND: Record<string, string> = {
  run: 'Run',
  task: 'Task',
  'outbound.blocked': 'Outbound blocked',
  'credential.revealed': 'Credential revealed',
  'permission.changed': 'Permission change',
  decision: 'Decision',
  change: 'Change',
};

/** What a row opens: its task, else the page it is about; null when it names neither. */
const opens = (it: HistoryItem) =>
  it.task ? `/task/${encodeURIComponent(it.task.id)}` : it.link?.startsWith('#/') ? newAddressFor(it.link) : null;

const WHO = [
  { value: 'everyone', label: 'Everyone' },
  { value: 'people', label: 'People' },
  { value: 'agents', label: 'Agents' },
] as const;

export function History({ who }: { who?: HistoryWho }) {
  const faces = useFaces();
  // The cursors of the pages after the first, each its own read.
  const [cursors, setCursors] = useState<string[]>([]);
  const pages = useQueries({ queries: ['', ...cursors].map((before) => historyPage(before)) });
  const names: Record<string, string> = Object.assign({}, ...pages.map((p) => p.data?.names ?? {}));
  const all = pages.flatMap((p) => p.data?.items ?? []);
  const items = who ? all.filter((it) => (who === 'agents') === it.actor.startsWith('bot:')) : all;
  const last = pages.at(-1);
  const next = last?.data?.next;
  const more = () => {
    if (!next || last?.isFetching || last?.isError) return;
    setCursors((c) => (c.includes(next) ? c : [...c, next]));
  };
  const paging = cursors.length > 0 && last?.isPending;
  const retry = cursors.length > 0 && last?.isError;
  const row = (it: HistoryItem) => {
    const name = faces[it.actor]?.name ?? names[it.actor] ?? it.actor;
    const title = [it.subject, it.result].filter(Boolean).join(': ') || (KIND[it.kind] ?? it.kind);
    const href = opens(it);
    const face = (
      <>
        <RowFace actor={it.actor} name={name} />
        <span className="row-title">
          <b>{name}</b> {title}
        </span>
        <Ago at={it.at} className="row-age" />
      </>
    );
    const tip = `${name}, ${title}`;
    return href ? (
      <Link className="row g-chg" href={href} title={tip}>
        {face}
      </Link>
    ) : (
      <div className="row g-chg" title={tip}>
        {face}
      </div>
    );
  };
  return (
    <>
      <div className="u-tools" data-target="setting:history">
        <Segmented
          label="Who"
          options={WHO}
          value={who ?? 'everyone'}
          onValueChange={(v) => void run('page.filter', { search: { who: v === 'everyone' ? null : v } }, { via: 'click' })}
        />
        {all.length > 0 && <span className="u-since">Since {fmtDate(all.at(-1)!.at)}</span>}
      </div>
      {items.length > 0 ? (
        <VirtualList className="set-vl" label="History" items={items} getKey={(it) => it.id} estimateSize={34} measure renderItem={row} onReachEnd={more} />
      ) : pages[0]?.data && !next && !paging && !retry ? <Empty title="Nothing yet" /> : null}
      {(retry || (items.length === 0 && (next || paging))) && (
        <div className="u-tools">
          {retry ? <Button busy={last.isFetching} onClick={() => void last.refetch()}>Try again</Button> : <Button busy={paging} onClick={more}>More</Button>}
        </div>
      )}
    </>
  );
}
