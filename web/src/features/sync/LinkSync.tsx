import { useQuery } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { consentRefusal, isSyncable, lockOf, wordsFor, type Refusal, type SyncableLink, type SyncPair, type SyncPreview, type Words } from './model';
import { consentSync, previewSync, stopSync, taskSyncQuery } from './queries';
import './sync.css';

/* "Sync title & status" on a Jira or Linear link (Task > Details > Links). Off, it opens the consent dialog: a dry run
   of what syncing would do, which the person consents to as shown. On, it says how the sync is and stops it. */

export interface LinkSyncProps {
  task: string;
  /** The task's pipeline: where its status mapping is set up. */
  pipeline: string;
  link: SyncableLink & { id: string; url: string };
}

const stateWord = (pair: SyncPair): { text: string; needs: boolean } => {
  if (pair.state === 'paused') return { text: 'Sync paused', needs: true };
  if (pair.fields.some((f) => f.shown === 'needs_you' && f.needs_owner)) return { text: 'Sync needs you', needs: true };
  return { text: pair.fields.some((f) => f.field === 'status' && f.shown !== 'off') ? 'Syncing' : 'Syncing title', needs: false };
};

/** The toggle at the end of a link's row; nothing for a link that cannot sync. */
export function LinkSync({ task, pipeline, link }: LinkSyncProps) {
  const sync = useQuery({ ...taskSyncQuery(task), enabled: isSyncable(link) });
  const [open, setOpen] = useState<'consent' | 'stop' | null>(null);
  if (!isSyncable(link)) return null;
  const pair = sync.data && sync.data.link_id === link.id ? sync.data : null;
  const on = !!pair && pair.state === 'active';
  const word = pair ? stateWord(pair) : null;
  const w = wordsFor(link.source ?? '');
  return (
    <>
      <button
        type="button"
        role="switch"
        aria-checked={on}
        className={`sync-toggle${on ? ' is-on' : ''}${word?.needs ? ' is-needs' : ''}`}
        title={on ? `Synced with ${w.label}` : `Sync this task's title and status with ${w.label}`}
        onClick={() => setOpen(on ? 'stop' : 'consent')}
      >
        {word?.text ?? 'Sync title & status'}
      </button>
      {open === 'consent' && <ConsentDialog task={task} pipeline={pipeline} link={link} words={w} onClose={() => setOpen(null)} />}
      {open === 'stop' && <StopDialog task={task} link={link.id} words={w} onClose={() => setOpen(null)} />}
    </>
  );
}

function StopDialog({ task, link, words: w, onClose }: { task: string; link: string; words: Words; onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  const stop = async () => {
    setBusy(true);
    try {
      await stopSync(task, link);
      toast({ text: 'Stopped syncing', kind: 'done' });
      onClose();
    } catch (e) {
      toast({ text: e instanceof Error ? e.message : "Couldn't stop it", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Stop syncing?"
      description={`The task and the ${w.label} issue keep what they have now and change on their own from here.`}
      actions={
        <>
          <Button variant="quiet" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" busy={busy} onClick={() => void stop()}>
            Stop syncing
          </Button>
        </>
      }
    />
  );
}

/** The consent dialog: the dry run, read again whenever the person changes what to sync. */
export function ConsentDialog({ task, pipeline, link, words: w, onClose }: LinkSyncProps & { words: Words; onClose: () => void }) {
  const [titleOnly, setTitleOnly] = useState(false);
  const [preview, setPreview] = useState<SyncPreview | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [failed, setFailed] = useState('');
  const [reading, setReading] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    previewSync(task, link.id, titleOnly).then(
      (p) => {
        if (!live) return;
        setPreview(p);
        setRefusal(null);
        setFailed('');
      },
      (e: unknown) => {
        if (!live) return;
        const code = e instanceof ApiError ? e.code : '';
        const said = e instanceof Error ? e.message : "Couldn't read what syncing would do";
        setPreview(null);
        setRefusal(consentRefusal(code, said, w));
        setFailed(said);
      },
    );
    return () => {
      live = false;
    };
  }, [task, link.id, titleOnly, reading, w]);

  const consent = async () => {
    if (!preview) return;
    setBusy(true);
    try {
      await consentSync(task, link.id, preview, titleOnly);
      toast({ text: `Syncing with ${w.label}`, kind: 'done' });
      onClose();
    } catch (e) {
      if (e instanceof ApiError && e.code === 'preview_changed') {
        toast({ text: 'What syncing does has changed. Look again.', kind: 'failed' });
        setReading((n) => n + 1);
      } else toast({ text: e instanceof Error ? e.message : "Couldn't start syncing", kind: 'failed' });
    } finally {
      setBusy(false);
    }
  };

  const lock = preview ? lockOf(preview.status_locked, w) : null;
  const both = !!preview?.fields.includes('status');
  const mapHref = `/settings/issue-sync?open=${encodeURIComponent(pipeline)}`;
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={both ? 'Sync title & status' : 'Sync the title'}
      description={`Nothing syncs until you confirm. ${w.label} changes come into Tico as the ${w.label} connection.`}
      actions={
        <>
          <Button variant="quiet" onClick={onClose}>
            Cancel
          </Button>
          {lock?.choices.includes('map') && (
            <Link href={mapHref} className="btn" onClick={onClose}>
              Set up status mapping
            </Link>
          )}
          {preview && (
            <Button variant="primary" busy={busy} onClick={() => void consent()}>
              {lock?.choices.includes('title_only') ? 'Title only' : 'Sync'}
            </Button>
          )}
        </>
      }
    >
      <div className="sync-consent" aria-busy={!preview && !failed}>
        {!preview && !failed && <p className="sync-note">Reading both sides…</p>}
        {failed && (
          <div className="sync-refusal" role="alert">
            <strong>{refusal?.title ?? "Couldn't read what syncing would do"}</strong>
            <span>{refusal?.text || failed}</span>
          </div>
        )}
        {preview && <PreviewBody preview={preview} words={w} lock={lock} titleOnly={titleOnly} onTitleOnly={setTitleOnly} />}
      </div>
    </Dialog>
  );
}

function PreviewBody({
  preview: p,
  words: w,
  lock,
  titleOnly,
  onTitleOnly,
}: {
  preview: SyncPreview;
  words: Words;
  lock: ReturnType<typeof lockOf>;
  titleOnly: boolean;
  onTitleOnly: (on: boolean) => void;
}) {
  const outside = p.readers.outside;
  const status = p.fields.includes('status');
  const title = p.start.title;
  const st = p.start.status;
  const differs = !!title.differs || (status && !!st.differs);
  return (
    <>
      <section className="sync-block" aria-label="Who can read">
        <h3>Who can read</h3>
        <div className="sync-sides">
          <div className="sync-side">
            <span>Tico</span>
            <span>{p.readers.tico.private ? `Private: ${p.readers.tico.who}` : p.readers.tico.who}</span>
          </div>
          <div className="sync-side">
            <span>
              {w.label}
              {outside.scope ? ` ${w.scope.toLowerCase()} ${outside.scope}` : ''}
            </span>
            <span>{outside.who}</span>
          </div>
        </div>
        <p className="sync-note">Tico can't list who reads {w.label}, or see when that changes.</p>
      </section>

      <section className="sync-block" aria-label="Starting values">
        <h3>Starting values</h3>
        <div className="sync-sides">
          <Side name="Title in Tico" value={title.tico} differs={!!title.differs} />
          <Side name={`Title in ${w.label}`} value={title.remote ?? 'Not read yet'} differs={!!title.differs} />
          {status && <Side name="Stage in Tico" value={`${st.tico ?? st.stage_id}${st.maps_to ? ` (sends ${st.maps_to})` : ''}`} differs={!!st.differs} />}
          {status && <Side name={`${w.status} in ${w.label}`} value={st.remote ?? 'Not read yet'} differs={!!st.differs} />}
        </div>
        {differs && <p className="sync-note">They differ. Pick which wins first: right after you sync, the task asks you.</p>}
      </section>

      {lock && (
        <section className="sync-block" aria-label={`${w.status} sync`}>
          <h3>{w.status}</h3>
          <p>{lock.line}</p>
          {lock.choices.includes('both') && (
            <div className="sync-choices">
              <Button variant="plain" onClick={() => onTitleOnly(false)}>
                Sync both
              </Button>
            </div>
          )}
        </section>
      )}
      {!lock && !titleOnly && (
        <div className="sync-choices">
          <Button variant="quiet" onClick={() => onTitleOnly(true)}>
            Title only
          </Button>
        </div>
      )}
      <div className="sync-pills">
        {p.fields.map((f) => (
          <Pill key={f}>{f === 'title' ? 'Title syncs' : `${w.status} syncs`}</Pill>
        ))}
      </div>
    </>
  );
}

function Side({ name, value, differs }: { name: string; value: string; differs: boolean }) {
  return (
    <div className={differs ? 'sync-side is-differs' : 'sync-side'}>
      <span>{name}</span>
      <span>{value || 'Empty'}</span>
    </div>
  );
}
