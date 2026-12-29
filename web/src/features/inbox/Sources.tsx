import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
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

const defaultAddMode = (src: InboxSource): InboxSourceMode => (src.modes.includes('mentions') ? 'mentions' : 'all');

type Group = { provider: string; label: string; items: InboxSource[] };

function groupByProvider(list: readonly InboxSource[]): Group[] {
  const byProvider = new Map<string, Group>();
  for (const src of list) {
    let group = byProvider.get(src.provider);
    if (!group) {
      group = { provider: src.provider, label: src.provider_label, items: [] };
      byProvider.set(src.provider, group);
    }
    group.items.push(src);
  }
  return [...byProvider.values()];
}

/** Top-of-Inbox selector for what feeds the person's Inbox: Tico & direct messages always appear; active external
    sources show inline by provider, and Add source picks from already-connected sources that are currently off
    without leaving the Inbox (with an explicit Connect a new tool link to Tools). */
export function Sources({
  onChanged,
  open: controlledOpen,
  onOpenChange: controlledOnOpenChange,
  asDialog = false,
}: {
  onChanged?: () => void;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  asDialog?: boolean;
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const [localOpen, setLocalOpen] = useState(false);
  const open = controlledOpen ?? localOpen;
  const setOpen = controlledOnOpenChange ?? setLocalOpen;
  const [picking, setPicking] = useState(false);
  const [filter, setFilter] = useState('');
  const [saving, setSaving] = useState<string | null>(null);
  const { data, isLoading, isError, refetch } = useQuery({ ...inboxSourcesQuery, enabled: open });

  const allSources = useMemo(() => data?.sources ?? [], [data?.sources]);
  const activeGroups = useMemo(() => groupByProvider(allSources.filter((s) => s.mode !== 'off')), [allSources]);
  const available = useMemo(() => allSources.filter((s) => s.mode === 'off'), [allSources]);
  const availableGroups = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const matched = q
      ? available.filter((s) => s.name.toLowerCase().includes(q) || s.provider_label.toLowerCase().includes(q))
      : available;
    return groupByProvider(matched);
  }, [available, filter]);

  const handleOpenChange = (next: boolean) => {
    setOpen(next);
    if (!next) {
      setPicking(false);
      setFilter('');
    }
  };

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

  const body = picking ? (
    <>
      <div className="ibx-src-head">
        <IconButton
          icon="chevron"
          label="Back to sources"
          size="sm"
          quiet
          className="ibx-back"
          onClick={() => {
            setPicking(false);
            setFilter('');
          }}
        />
        {!asDialog && <p className="ibx-sources-t">Add source</p>}
      </div>

      {available.length > 5 && (
        <div className="ibx-src-filter">
          <Field
            label="Filter sources"
            labelHidden
            value={filter}
            onValueChange={setFilter}
            placeholder="Filter sources…"
          />
        </div>
      )}

      {isLoading ? (
        <p className="ibx-src-empty">Loading…</p>
      ) : isError ? (
        <p className="ibx-src-empty" role="alert">
          Couldn’t load sources.{' '}
          <Button variant="quiet" onClick={() => void refetch()}>
            Retry
          </Button>
        </p>
      ) : available.length === 0 ? (
        <p className="ibx-src-empty">Everything connected is already in your Inbox.</p>
      ) : availableGroups.length === 0 ? (
        <p className="ibx-src-empty">No matching sources</p>
      ) : (
        availableGroups.map((group) => (
          <section key={group.provider} className="ibx-src-group" aria-label={group.label}>
            <p className="ibx-src-sec">{group.label}</p>
            <ul className={group.items.length > 5 ? 'ibx-sources-l ibx-src-scroll' : 'ibx-sources-l'}>
              {group.items.map((src) => {
                const sub = src.status === 'reconnect' ? 'Reconnect in Tools' : src.detail;
                const busy = saving === src.id;
                return (
                  <li key={src.id} className="ibx-src-mode-row">
                    <span className="ibx-src-text" title={src.name}>
                      <span className="ibx-src-ch-name">{src.name}</span>
                      {sub ? <small className={src.status === 'reconnect' ? 'ibx-src-warn' : undefined}>{sub}</small> : null}
                    </span>
                    <Button
                      variant="quiet"
                      disabled={busy}
                      aria-label={`Add ${src.name}`}
                      onClick={() => void setMode(src, defaultAddMode(src))}
                    >
                      Add
                    </Button>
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
          handleOpenChange(false);
          void navigate({ to: '/library/tools' });
        }}
      >
        Connect tool
      </Button>
    </>
  ) : (
    <>
      {!asDialog && <p className="ibx-sources-t">What feeds your Inbox</p>}
      <div className="ibx-src-always">
        <Icon name="tasks" />
        <span>
          <b>Tico &amp; direct messages</b>
          <small>Always included</small>
        </span>
      </div>

      {isLoading ? (
        <p className="ibx-src-empty">Loading…</p>
      ) : isError ? (
        <p className="ibx-src-empty" role="alert">
          Couldn’t load sources.{' '}
          <Button variant="quiet" onClick={() => void refetch()}>
            Retry
          </Button>
        </p>
      ) : activeGroups.length === 0 ? (
        <p className="ibx-src-empty">
          {available.length > 0 ? 'Only Tico & direct messages are in your Inbox.' : 'No external sources connected'}
        </p>
      ) : (
        activeGroups.map((group) => (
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

      <Button variant="quiet" icon="plus" onClick={() => setPicking(true)}>
        Add source
      </Button>
    </>
  );

  if (asDialog) {
    return (
      <Dialog open={open} onOpenChange={handleOpenChange} title={picking ? 'Add source' : 'What feeds your Inbox'} className="ibx-sources-dialog">
        <div className="ibx-sources-dialog-body">{body}</div>
      </Dialog>
    );
  }

  return (
    <Popover
      open={open}
      onOpenChange={handleOpenChange}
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
      {body}
    </Popover>
  );
}
