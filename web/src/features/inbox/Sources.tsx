import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { mailboxesQuery } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { Icon, type IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Popover } from '@/kit/Popover';
import { Switch } from '@/kit/Switch';
import { usePref } from '@/prefs';
import type { Lane } from './queries';

export type Source = Exclude<Lane, 'all'>;

/** `tico-next:inbox.sources.off.v1`: the sources turned off here, whose cards the feed leaves out (every one is on at
    first). */
const OFF_PREF = 'inbox.sources.off.v1';

/** The sources turned off, a way to turn one on or off, and a way to turn them all on. */
export function useSourcesOff(): [ReadonlySet<Source>, (s: Source, on: boolean) => void, () => void] {
  const [off, setOff] = usePref<Source[]>(OFF_PREF, []);
  // read again on each draw, the same set while the same sources are off
  const key = off.join(',');
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the key says which sources; the array is new each draw
  const set = useMemo(() => new Set(off), [key]);
  return [set, (s, on) => setOff(on ? off.filter((x) => x !== s) : [...new Set([...off, s])]), () => setOff([])];
}

const ROWS: { id: Source; label: string; icon: IconName }[] = [
  { id: 'tasks', label: 'Tasks & Approvals', icon: 'tasks' },
  { id: 'threads', label: 'Team DMs & Threads', icon: 'threads' },
  { id: 'mail', label: 'Email', icon: 'mail' },
];

/** What feeds the Inbox, each with how many of its cards wait and a switch that leaves its cards out of the feed here;
    Email names the mailboxes connected. Add source opens the tools to connect one. */
export function Sources({ counts, off, onChange }: { counts?: Partial<Record<Source, number>>; off: ReadonlySet<Source>; onChange: (s: Source, on: boolean) => void }) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const boxes = useQuery({ ...mailboxesQuery, enabled: open }).data;
  const mail = boxes === undefined ? '' : boxes.length ? boxes.map((b) => b.address).join(', ') : 'Not connected';
  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      side="bottom"
      align="end"
      className="ibx-sources"
      label="Inbox sources"
      trigger={
        <IconButton icon="sliders" label={off.size ? `Sources, ${off.size} off` : 'Sources'} quiet className={off.size ? 'ibx-src-on' : undefined} />
      }
    >
      <p className="ibx-sources-t">What feeds your Inbox</p>
      <ul className="ibx-sources-l">
        {ROWS.map((r) => {
          const n = counts?.[r.id];
          return (
            <li key={r.id}>
              <Switch
                checked={!off.has(r.id)}
                onCheckedChange={(on) => onChange(r.id, on)}
                label={
                  <span className="ibx-source-row">
                    <Icon name={r.icon} />
                    <span>
                      <b>{r.label}</b>
                      {r.id === 'mail' && mail && <small>{mail}</small>}
                    </span>
                    {n ? <span className="ibx-source-n">{n}</span> : null}
                  </span>
                }
              />
            </li>
          );
        })}
      </ul>
      <Button
        variant="quiet"
        icon="plus"
        onClick={() => {
          setOpen(false);
          void navigate({ to: '/library/tools' });
        }}
      >
        Add source
      </Button>
    </Popover>
  );
}
