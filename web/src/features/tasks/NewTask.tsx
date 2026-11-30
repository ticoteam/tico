import { useRef, useState } from 'react';
import { useAction } from '@/actions';
import { useActors } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib';
import type { Pipeline } from './queries';

/** A failure that may have been filed anyway (no answer came, the server broke off, or its answer broke off on the way
    and could not be read: `failed: …`, a thrown error that is not the server's): Create again resends it as it was, with
    the same Idempotency-Key, so it lands once. Any answer the server gave takes a new key. */
const UNSURE = /^(network|starting|http_5\d\d)$|^failed: /;

/** New task: title, pipeline and owner, then Create (list.js newTask). The row shows at once, in `stage` when one is
    given; the dialog stays open, busy, until the server has the task, and keeps the title when it refuses. */
export function NewTask({
  open,
  onOpenChange,
  pipelines,
  pipeline,
  stage = null,
  owner,
  tag,
  initialTitle = '',
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  pipelines: readonly Pipeline[];
  pipeline: string;
  /** A stage head's "+": the stage it lands in, while the pipeline stays the same. */
  stage?: string | null;
  owner: string | null;
  /** From a tag's page: the task is filed with the tag on it (`tags.newTask`). */
  tag?: { id: string; key: string };
  /** The title it opens with (search's Add: the words searched for). Read as it opens: each caller mounts it to open. */
  initialTitle?: string;
}) {
  const create = useAction(tag ? 'tags.newTask' : 'tasks.create');
  const actors = useActors();
  const [title, setTitle] = useState(initialTitle);
  const [into, setInto] = useState(pipeline);
  const [who, setWho] = useState<string>(owner ?? '');
  const [busy, setBusy] = useState(false);
  // Enter and a press in the same tick: the state above is not read again until the next render
  const sending = useRef(false);
  // The draft as last sent and its Idempotency-Key: the same draft sent again keeps it, a changed one takes a new one.
  const sent = useRef<{ draft: string; key: string } | null>(null);
  const ready = title.trim().length > 0;
  const submit = async () => {
    if (!ready || sending.current) return;
    sending.current = true;
    setBusy(true);
    try {
      const fields = { title: title.trim(), pipeline: into, owner: who || null };
      const draft = JSON.stringify([fields, tag?.id ?? null, into === pipeline ? stage : null]);
      if (sent.current?.draft !== draft) sent.current = { draft, key: newId() };
      const once = sent.current.key;
      const r = tag
        ? await create.run({ ...fields, tag: tag.id, key: tag.key, once })
        : await create.run({ ...fields, stage: into === pipeline ? stage : null, once });
      // Refused: the draft stays to send again. Filed but not moved to `stage` is filed (the action says why it stayed
      // in the first stage), so it closes: Create again would file a second task.
      if (!r.ok) {
        if (!UNSURE.test(r.error ?? '')) sent.current = null;
        if (!r.told) toast({ text: "Couldn't create the task", ...(r.why && { name: r.why }), kind: 'failed' });
        return;
      }
      sent.current = null;
      setTitle('');
      onOpenChange(false);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  };
  return (
    <Dialog
      open={open}
      // not while it is sent: its answer closes it, or keeps the draft
      onOpenChange={(next) => {
        if (next || !sending.current) onOpenChange(next);
      }}
      title="New task"
      actions={
        <>
          <Button disabled={busy} onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button variant="primary" disabled={!ready} busy={busy} onClick={submit}>
            Create
          </Button>
        </>
      }
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <Field label="Title" value={title} onValueChange={setTitle} autoFocus />
      </form>
      <Select label="Pipeline" options={pipelines.map((p) => ({ value: p.id, label: p.name }))} value={into} onValueChange={setInto} />
      <Select label="Owner" options={actors.map((a) => ({ value: a.id, label: a.name }))} value={who || null} onValueChange={setWho} placeholder="Nobody" />
    </Dialog>
  );
}
