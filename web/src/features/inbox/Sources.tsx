import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Popover } from '@/kit/Popover';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { inboxSourcesQuery, saveInboxSources, type SlackChannelMode } from './queries';

const MODES: { value: SlackChannelMode; label: string }[] = [
  { value: 'mentions', label: 'Mentions' },
  { value: 'all', label: 'All' },
  { value: 'off', label: 'Off' },
];

/** Top-of-Inbox selector for what feeds the person's Inbox: Tico tasks, threads and Slack DMs always appear;
    readable email inboxes toggle on/off; each linked Slack channel chooses Mentions, All or Off. */
export function Sources({ onChanged }: { onChanged?: () => void }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState<string | null>(null);
  const { data, isLoading } = useQuery({ ...inboxSourcesQuery, enabled: open });

  const mailboxes = data?.mailboxes ?? [];
  const slackChannels = data?.slack_channels ?? [];

  const toggleMailbox = async (address: string, enabled: boolean) => {
    setSaving(`mail:${address}`);
    try {
      await saveInboxSources({ mailboxes: { [address]: enabled } }, client);
      onChanged?.();
    } catch {
      toast({ text: "Couldn't update email source", kind: 'failed' });
    } finally {
      setSaving(null);
    }
  };

  const setChannelMode = async (threadId: string, mode: SlackChannelMode) => {
    setSaving(`slack:${threadId}`);
    try {
      await saveInboxSources({ slack_channels: { [threadId]: mode } }, client);
      onChanged?.();
    } catch {
      toast({ text: "Couldn't update Slack channel source", kind: 'failed' });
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
          <b>Tico &amp; Slack DMs</b>
          <small>Always included</small>
        </span>
      </div>

      <p className="ibx-src-sec">Email</p>
      {isLoading ? (
        <p className="ibx-src-empty">Loading…</p>
      ) : mailboxes.length === 0 ? (
        <p className="ibx-src-empty">No email inboxes connected</p>
      ) : (
        <ul className="ibx-sources-l">
          {mailboxes.map((box) => (
            <li key={box.id}>
              <Switch
                checked={box.enabled}
                disabled={saving === `mail:${box.address}`}
                onCheckedChange={(on) => void toggleMailbox(box.address, on)}
                label={
                  <span className="ibx-source-row">
                    <Icon name="mail" />
                    <span className="ibx-src-text">
                      <b>{box.address}</b>
                      {box.sync === 'signin' ? (
                        <small className="ibx-src-warn">Reconnect Google in Tools</small>
                      ) : box.kind === 'shared' ? (
                        <small>Shared inbox</small>
                      ) : null}
                    </span>
                  </span>
                }
              />
            </li>
          ))}
        </ul>
      )}

      <p className="ibx-src-sec">Slack channels</p>
      {isLoading ? (
        <p className="ibx-src-empty">Loading…</p>
      ) : slackChannels.length === 0 ? (
        <p className="ibx-src-empty">No linked Slack channels</p>
      ) : (
        <ul className="ibx-sources-l ibx-src-scroll">
          {slackChannels.map((ch) => (
            <li key={ch.thread_id} className="ibx-src-slack-row">
              <span className="ibx-src-ch-name" title={ch.name}>
                {ch.name}
              </span>
              <span className="ibx-seg" role="group" aria-label={`${ch.name} inbox feed`}>
                {MODES.map((m) => (
                  <button
                    key={m.value}
                    type="button"
                    className={ch.mode === m.value ? 'ibx-seg-b is-on' : 'ibx-seg-b'}
                    aria-pressed={ch.mode === m.value}
                    disabled={saving === `slack:${ch.thread_id}`}
                    onClick={() => {
                      if (ch.mode !== m.value) void setChannelMode(ch.thread_id, m.value);
                    }}
                  >
                    {m.label}
                  </button>
                ))}
              </span>
            </li>
          ))}
        </ul>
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
