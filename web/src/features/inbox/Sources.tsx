import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Popover } from '@/kit/Popover';
import { Segmented, type SegmentedOption } from '@/kit/Segmented';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { inboxSourcesQuery, saveInboxSources, type InboxSource, type InboxSourceMode } from './queries';

const MODE_LABELS: Record<InboxSourceMode, string> = {
  mentions: 'Mentions',
  all: 'All',
  off: 'Off',
};

const isToggle = (modes: readonly InboxSourceMode[]) =>
  modes.length === 2 && modes.includes('all') && modes.includes('off');

/** Top-of-Inbox selector for what feeds the person's Inbox: Tico & direct messages always appear; every external
    source registered on the server is grouped by provider and uses a Switch (all/off) or Segmented control
    (mentions/all/off). */
export function Sources({ onChanged }: { onChanged?: () => void }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState<string | null>(null);
  const { data, isLoading } = useQuery({ ...inboxSourcesQuery, enabled: open });

  const groups = useMemo(() => {
    const byProvider = new Map<string, { provider: string; label: string; items: InboxSource[] }>();
    for (const src of data?.sources ?? []) {
      let group = byProvider.get(src.provider);
      if (!group) {
        group = { provider: src.provider, label: src.provider_label, items: [] };
        byProvider.set(src.provider, group);
      }
      group.items.push(src);
    }
    return [...byProvider.values()];
  }, [data?.sources]);

  const setMode = async (source: InboxSource, mode: InboxSourceMode) => {
    setSaving(source.id);
    try {
      await saveInboxSources({ modes: { [source.id]: mode } }, client);
      onChanged?.();
    } catch (err) {
      toast({ text: err instanceof ApiError ? err.message : `Couldn't update ${source.name}`, kind: 'failed' });
    } finally {
      setSaving(null);
    }
  };

  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      side="bottom"
      align="end"
      className="ibx-sources"
      label="Inbox sources"
      trigger={
        <Button variant="quiet" icon="sliders" aria-label="Sources" className="ibx-src-btn">
          Sources
        </Button>
      }
    >
      <p className="ibx-sources-t">What feeds your Inbox</p>
      <div className="ibx-src-always">
        <Icon name="tasks" />
        <span>
          <b>Tico &amp; direct messages</b>
          <small>Always included</small>
        </span>
      </div>

      {isLoading ? (
        <p className="ibx-src-empty">Loading…</p>
      ) : groups.length === 0 ? (
        <p className="ibx-src-empty">No external sources connected</p>
      ) : (
        groups.map((group) => (
          <section key={group.provider} className="ibx-src-group" aria-label={group.label}>
            <p className="ibx-src-sec">{group.label}</p>
            <ul className={group.items.length > 5 ? 'ibx-sources-l ibx-src-scroll' : 'ibx-sources-l'}>
              {group.items.map((src) => {
                const sub = src.status === 'reconnect' ? 'Reconnect in Tools' : src.detail;
                const busy = saving === src.id;
                if (isToggle(src.modes)) {
                  return (
                    <li key={src.id}>
                      <Switch
                        checked={src.mode === 'all'}
                        disabled={busy}
                        onCheckedChange={(on) => void setMode(src, on ? 'all' : 'off')}
                        label={
                          <span className="ibx-source-row">
                            <span className="ibx-src-text">
                              <b>{src.name}</b>
                              {sub ? <small className={src.status === 'reconnect' ? 'ibx-src-warn' : undefined}>{sub}</small> : null}
                            </span>
                          </span>
                        }
                      />
                    </li>
                  );
                }
                const options: SegmentedOption<InboxSourceMode>[] = src.modes.map((m) => ({
                  value: m,
                  label: MODE_LABELS[m],
                }));
                return (
                  <li key={src.id} className="ibx-src-mode-row">
                    <span className="ibx-src-text" title={src.name}>
                      <span className="ibx-src-ch-name">{src.name}</span>
                      {sub ? <small className={src.status === 'reconnect' ? 'ibx-src-warn' : undefined}>{sub}</small> : null}
                    </span>
                    <Segmented
                      label={`${src.name} inbox feed`}
                      options={options}
                      value={src.mode}
                      disabled={busy}
                      onValueChange={(next) => {
                        if (next !== src.mode) void setMode(src, next);
                      }}
                    />
                  </li>
                );
              })}
            </ul>
          </section>
        ))
      )}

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
