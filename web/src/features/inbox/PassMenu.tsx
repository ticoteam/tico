import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusalFor } from '@/actions';
import { operation } from '@/api/client';
import { meQuery, useIdentities, type ActorIdentity } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Combobox } from '@/kit/Combobox';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Popover } from '@/kit/Popover';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib/ids';
import { readPref, writePref } from '@/prefs';
import type { InboxItem } from './queries';
import { passToTeam, type Triage } from './triage';

const RECENT_KEY = 'inbox.pass.recent.v1';
const MAX_RECENT = 5;

function readRecents(): string[] {
  const saved = readPref<string[] | null>(RECENT_KEY, null);
  return Array.isArray(saved) ? saved.filter((x): x is string => typeof x === 'string').slice(0, MAX_RECENT) : [];
}

function saveRecents(added: readonly string[]): void {
  const merged = [...added, ...readRecents().filter((id) => !added.includes(id))].slice(0, MAX_RECENT);
  writePref(RECENT_KEY, merged);
}

export interface PassMenuProps {
  item: InboxItem;
  triage: Triage;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  icon?: boolean;
  /** Render as a modal Dialog without a trigger button (used by mobile More > Delegate). */
  asDialog?: boolean;
  onPassed?: (threadId: string) => void;
}

/** Anchored popover (desktop) / bottom sheet (phone) to pass an Inbox item to 1+ people or bots via a linked Team
    side chat, with an optional Assign task action for longer tracked work. */
export function PassMenu({ item, triage, open, onOpenChange, icon = false, asDialog = false, onPassed }: PassMenuProps) {
  const me = useQuery(meQuery).data?.id;
  const actors = useIdentities()?.actors ?? [];
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  const [note, setNote] = useState('');
  const [wait, setWait] = useState(true);
  const [shareMail, setShareMail] = useState(true);
  const [busy, setBusy] = useState(false);

  const reset = () => {
    setPickedIds([]);
    setNote('');
    setWait(true);
    setShareMail(true);
  };

  const handleOpenChange = (next: boolean) => {
    onOpenChange(next);
    if (!next) reset();
  };

  const picked = pickedIds.map((id) => actors.find((a) => a.id === id)).filter((a): a is ActorIdentity => !!a);
  const available = actors.filter((a) => a.id !== me && !pickedIds.includes(a.id));
  const recentActors = readRecents()
    .map((id) => available.find((a) => a.id === id))
    .filter((a): a is ActorIdentity => !!a);

  const togglePick = (id: string) => {
    setPickedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const submit = async (assignTask: boolean) => {
    if (!pickedIds.length || busy) return;
    setBusy(true);
    try {
      const taskIds: string[] = [];
      const mailUnshared = item.lane === 'mail' && !shareMail;
      if (assignTask) {
        try {
          const created = await operation(
            'POST /api/v2/tasks',
            {
              body: {
                title: mailUnshared ? 'Email follow-up' : item.title || item.subject || 'Inbox follow-up',
                pipeline: 'general',
                owner: pickedIds[0],
                private: true,
                readers: pickedIds,
                ...(note.trim() ? { message: note.trim() } : {}),
              },
            },
            { idempotencyKey: newId() },
          );
          if ('held' in created && created.held) {
            toast({ text: 'Task held for review' });
            return;
          }
          const tid = (created as { task?: { id?: string } }).task?.id;
          if (tid) taskIds.push(tid);
        } catch (e) {
          toast(refusalFor(e, "Couldn't assign task"));
          return;
        }
      }
      saveRecents(pickedIds);
      const res = await passToTeam(
        triage,
        item,
        {
          item_ref: item.item_ref,
          to: pickedIds,
          note: note.trim(),
          wait,
          share_mail: item.lane === 'mail' ? shareMail : false,
          title: mailUnshared ? '' : item.title || item.subject || '',
          ...(taskIds.length ? { task_ids: taskIds } : {}),
        },
        picked.map((a) => a.name),
      );
      if (res) {
        handleOpenChange(false);
        onPassed?.(res.thread_id);
      }
    } finally {
      setBusy(false);
    }
  };

  const body = (
    <>
      {!asDialog && <p className="ibx-info-title">Pass to team or agent</p>}
      {recentActors.length > 0 && (
        <div className="ibx-pass-recents" aria-label="Recent teammates">
          {recentActors.map((a) => (
            <button key={a.id} type="button" className="ibx-pass-chip" onClick={() => togglePick(a.id)}>
              <Avatar kind={a.kind} name={a.name} hue={a.hue} size={22} decorative />
              <span>{a.name}</span>
            </button>
          ))}
        </div>
      )}
      <Combobox
        label="People or agents"
        labelHidden
        placeholder="Add person or agent…"
        items={available.map((a) => ({
          value: a.id,
          label: a.name,
          lead: <Avatar kind={a.kind} name={a.name} hue={a.hue} size={16} decorative />,
        }))}
        value={null}
        onValueChange={(v) => {
          if (v) togglePick(v);
        }}
      />
      {picked.length > 0 && (
        <div className="to-list ibx-pass-picked">
          {picked.map((a) => (
            <span key={a.id} className="to-chip">
              <Avatar kind={a.kind} name={a.name} hue={a.hue} size={16} decorative />
              {a.name}
              <button type="button" aria-label={`Remove ${a.name}`} onClick={() => togglePick(a.id)}>
                <Icon name="close" />
              </button>
            </span>
          ))}
        </div>
      )}
      <Field
        label="Note"
        labelHidden
        area
        value={note}
        onValueChange={setNote}
        placeholder="Ask a question or give context…"
      />
      {item.lane === 'mail' && (
        <div className="ibx-pass-share">
          <button
            type="button"
            className={shareMail ? 'ibx-share-chip is-on' : 'ibx-share-chip'}
            onClick={() => setShareMail((s) => !s)}
          >
            <Icon name={shareMail ? 'check' : 'plus'} />
            <span>{shareMail ? 'Includes email thread' : 'Share email thread'}</span>
          </button>
        </div>
      )}
      <Switch checked={wait} onCheckedChange={setWait} label="Wait for them (move to With others)" />
      <p className="ibx-pass-hint">Opens a private Team chat — external senders never see it. Agents wake on @mention.</p>
      <div className="ibx-pass-acts">
        <Button variant="quiet" disabled={!pickedIds.length || busy} onClick={() => void submit(true)}>
          Assign task
        </Button>
        <Button variant="primary" busy={busy} disabled={!pickedIds.length || busy} onClick={() => void submit(false)}>
          Pass
        </Button>
      </div>
    </>
  );

  if (asDialog) {
    return (
      <Dialog open={open} onOpenChange={handleOpenChange} title="Pass to team or agent" className="ibx-pass-dialog">
        <div className="ibx-pass-dialog-body">{body}</div>
      </Dialog>
    );
  }

  return (
    <Popover
      open={open}
      onOpenChange={handleOpenChange}
      side="top"
      align="end"
      className="ibx-pass-pop"
      label="Pass to teammates or agents"
      trigger={
        icon ? (
          <IconButton icon="person" label="Pass" className="ibx-icon" />
        ) : (
          <Button icon="person">Pass</Button>
        )
      }
    >
      {body}
    </Popover>
  );
}
