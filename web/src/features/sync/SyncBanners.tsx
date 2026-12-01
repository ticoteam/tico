import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { ConsentDialog } from './LinkSync';
import { banners, isSyncable, wordsFor, type Banner, type BannerAction, type SyncPair } from './model';
import { resolveSync, stopSync, taskSyncQuery, type Resolution } from './queries';
import './sync.css';

/* What a synced task shows above its details while its sync waits on a person (plan B-5): Held by Tico, Both changed,
   Unsure, refused by the tracker, or Paused. Each answer goes to the server as the person; a refusal is said in the
   banner, and a held move refused for what it misses asks for a reason to move it anyway. */

export interface SyncBannersProps {
  task: string;
  pipeline: string;
  links: { id: string; url: string; source?: string | null; item_type?: string | null; connection_id?: string | null }[];
}

export function SyncBanners({ task, pipeline, links }: SyncBannersProps) {
  const syncable = links.some(isSyncable);
  const sync = useQuery({ ...taskSyncQuery(task), enabled: syncable });
  if (!syncable) return null;
  const pair = sync.data;
  const link = pair ? links.find((l) => l.id === pair.link_id) : undefined;
  const shown = pair ? banners(pair, link?.url ?? '') : [];
  // One polite live region that stays while no banner shows, so a hold, a pause or a refusal arriving is read out.
  // Each banner is keyed by the hold it shows: a new hold on the same field starts afresh, with no earlier reason.
  return (
    <div className="sync-banners" role="status">
      {pair &&
        shown.map((b) => <SyncBanner key={`${b.kind}-${b.field ?? 'pair'}-${b.seen ?? ''}`} banner={b} pair={pair} task={task} pipeline={pipeline} link={link} />)}
    </div>
  );
}

function SyncBanner({ banner: b, pair, task, pipeline, link }: { banner: Banner; pair: SyncPair; task: string; pipeline: string; link?: SyncBannersProps['links'][number] }) {
  const w = wordsFor(pair.provider);
  const [busy, setBusy] = useState<string | null>(null);
  const [said, setSaid] = useState('');
  const [why, setWhy] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);

  const press = async (a: BannerAction) => {
    if (a.choice === 'confirm') return setConfirming(true);
    setBusy(a.choice);
    setSaid('');
    try {
      if (a.choice === 'stop') {
        await stopSync(task, pair.link_id);
        toast({ text: 'Stopped syncing', kind: 'done' });
      } else if (b.field) {
        await resolveSync(task, b.field, a.choice as Resolution, a.choice === 'move_as_me' ? why?.trim() || undefined : undefined, b.seen);
      }
    } catch (e) {
      setSaid(e instanceof Error ? e.message : "Couldn't do that");
      // A move the stage's checks refused (task_not_met) can still go with a reason, as any person's move can; no
      // reason helps any other refusal.
      if (a.choice === 'move_as_me' && why === null && e instanceof ApiError && e.code === 'task_not_met') setWhy('');
    } finally {
      setBusy(null);
    }
  };

  return (
    <section className={`sync-banner is-${b.kind}`} aria-label={b.title}>
      <div className="sync-banner-top">
        <strong>{b.title}</strong>
        {b.field && <Pill>{b.field === 'title' ? 'Title' : w.status}</Pill>}
        <span className="sync-note">
          {w.label} {pair.external_key}
        </span>
      </div>
      {b.line && <p className="sync-banner-line">{b.line}</p>}
      {b.missing && b.missing.length > 0 && (
        <div className="sync-pills" aria-label="Not met">
          {b.missing.map((m) => (
            <Pill key={m} flag>
              {m}
            </Pill>
          ))}
        </div>
      )}
      {b.sides && (
        <div className="sync-sides">
          <div className="sync-side is-differs">
            <span>Tico</span>
            <span>{b.sides.tico || 'Empty'}</span>
          </div>
          <div className="sync-side is-differs">
            <span>{w.label}</span>
            <span>{b.sides.remote || 'Empty'}</span>
          </div>
        </div>
      )}
      {b.reason && b.reason !== b.line && <p className="sync-banner-line">{b.reason}</p>}
      {said && (
        <p className="sync-banner-line" role="alert">
          {said}
        </p>
      )}
      {why !== null && (
        <input className="sync-why" aria-label="Why move it anyway" placeholder="Why move it anyway" value={why} onChange={(e) => setWhy(e.target.value)} />
      )}
      <div className="sync-banner-row">
        {b.open && (
          <a href={b.open} target="_blank" rel="noreferrer">
            Open in {w.label}
          </a>
        )}
        {b.actions.map((a) =>
          a.choice === 'map' ? (
            <Link key={a.choice} className="btn btn-fill" href={`/settings/issue-sync?open=${encodeURIComponent(pipeline)}`}>
              {a.label}
            </Link>
          ) : (
            <Button key={a.choice} variant={a.primary ? 'primary' : 'plain'} busy={busy === a.choice} disabled={!!busy && busy !== a.choice} onClick={() => void press(a)}>
              {a.label}
            </Button>
          ),
        )}
      </div>
      {confirming && link && <ConsentDialog task={task} pipeline={pipeline} link={link} words={w} onClose={() => setConfirming(false)} />}
    </section>
  );
}
