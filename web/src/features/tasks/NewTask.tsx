import { useRouter } from '@tanstack/react-router';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useAction } from '@/actions';
import { useIdentities } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib';
import { taskHref } from './parts';
import { holdsNew, listParams, type Filters, type Pipeline, type TaskItem } from './queries';
import './tasks.css';

/** The longest title a task takes (tasks.create). */
const TITLE_MAX = 300;

/** A failure that may have been filed anyway (no answer came, the server broke off, or its answer broke off on the way
    and could not be read: `failed: …`, a thrown error that is not the server's): Add again resends it as it was, with
    the same Idempotency-Key, so it lands once. Any answer the server gave takes a new key. */
const UNSURE = /^(network|starting|http_5\d\d)$|^failed: /;

/** How long "Added to <pipeline> ›" stays when the new task lands out of sight. */
const ADDED_MS = 4000;

/** The owner chip's "nobody": actor ids always carry a kind (`human:`, `bot:`), so this names none of them. */
const NOBODY = 'nobody';

/** Whether a pipeline's board or list under `filters` shows the task as saved: in that pipeline, a list that holds it
    (`holdsNew`: when unsure it says no, so the link to it is never missing), and not in a stage drawn shut (`folded`). */
export function landsIn(pipeline: string, filters: Filters, t: TaskItem, folded: readonly string[] = []): boolean {
  return t.pipeline_id === pipeline && holdsNew(listParams(pipeline, filters), t) && !(t.stage_id && folded.includes(t.stage_id));
}

/** New task, the Add sheet (P9): a title, a description, the defaults as chips (pipeline, stage, owner), Cancel and Add.
    On a phone it is a sheet on the keyboard. The row shows at once; the sheet stays, busy and unchanged, until the
    server has the task, and keeps the draft when it refuses. When the page's list will not show the task as saved,
    "Added to <pipeline> ›" stays 4 s and opens it. */
export function NewTask({
  open,
  onOpenChange,
  pipelines,
  pipeline,
  stage = null,
  owner,
  tag,
  initialTitle = '',
  shows = (t) => t.pipeline_id === pipeline,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  pipelines: readonly Pipeline[];
  pipeline: string;
  /** A stage head's "+": the stage it lands in, while the pipeline stays the same. */
  stage?: string | null;
  owner: string | null;
  /** From a tag's page: the task is filed with the tag on it (`tags.newTask`), in its pipeline's first stage. */
  tag?: { id: string; key: string };
  /** The title it opens with (search's Add: the words searched for). Read as it opens: each caller mounts it to open. */
  initialTitle?: string;
  /** Whether the list on screen shows the task as the server saved it (its pipeline, stage, owner and title): when not,
      "Added to <pipeline> ›" says where it went. By default the list is `pipeline`'s, unfiltered and open. */
  shows?: (saved: TaskItem) => boolean;
}) {
  const create = useAction(tag ? 'tags.newTask' : 'tasks.create');
  const actors = useIdentities()?.actors ?? [];
  const router = useRouter();
  const firstOf = (p: string) => pipelines.find((x) => x.id === p)?.stages[0]?.id ?? null;
  const [title, setTitle] = useState(initialTitle);
  const [openedTitle] = useState(initialTitle);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [about, setAbout] = useState('');
  const [into, setInto] = useState(pipeline);
  const [at, setAt] = useState<string | null>(stage ?? firstOf(pipeline));
  const [who, setWho] = useState<string>(owner ?? '');
  const [busy, setBusy] = useState(false);
  // Enter and a press in the same tick: the state above is not read again until the next render
  const sending = useRef(false);
  // The draft as last sent and its Idempotency-Key: the same draft sent again keeps it, a changed one takes a new one.
  const sent = useRef<{ draft: string; key: string } | null>(null);
  // A refusal gives the title back its focus (busy took it away)
  const titleBox = useRef<HTMLInputElement>(null);
  const refused = useRef(false);
  // a title opened from search's words can be longer than a task takes: it stays, and says so, until cut
  const long = title.trim().length > TITLE_MAX;
  const ready = title.trim().length > 0 && !long;
  const chosen = pipelines.find((p) => p.id === into);
  // another pipeline starts at its first stage; back on the page's own, at the stage it opened with
  const pick = (p: string) => {
    setInto(p);
    setAt(p === pipeline && stage ? stage : firstOf(p));
  };
  const submit = async () => {
    if (!ready || sending.current) return;
    sending.current = true;
    setBusy(true);
    try {
      const fields = { title: title.trim(), pipeline: into, owner: who || null, message: about.trim() || null };
      // it is filed into the first stage: only another one is a move once it lands (a tag's New task files it there)
      const moveTo = !tag && at && at !== firstOf(into) ? at : null;
      // the key is the create's: the move is its own request after it, so a new stage keeps the key
      const draft = JSON.stringify([fields, tag?.id ?? null]);
      if (sent.current?.draft !== draft) sent.current = { draft, key: newId() };
      const once = sent.current.key;
      const r = tag ? await create.run({ ...fields, tag: tag.id, key: tag.key, once }) : await create.run({ ...fields, stage: moveTo, once });
      // Refused: the draft stays to send again. Filed but not moved to its stage is filed (the action says why it stayed
      // in the first stage), so it closes: Add again would file a second task.
      if (!r.ok) {
        refused.current = true;
        if (!UNSURE.test(r.error ?? '')) sent.current = null;
        if (!r.told) toast({ text: "Couldn't create the task", ...(r.why && { name: r.why }), kind: 'failed' });
        return;
      }
      sent.current = null;
      const task = r.out as TaskItem | undefined;
      // Out of sight as saved (another pipeline, a filter it misses, a stage drawn shut, an owner the stage picked):
      // where it went, and the way to it. In sight, its row at the top of the list says so.
      if (task && !shows(task)) {
        const go = () => void router.navigate({ href: taskHref(into, task) });
        toast({ text: `Added to ${chosen?.name ?? 'its pipeline'}`, action: { label: '›', aria: 'Open the task', run: go }, timeout: ADDED_MS });
      }
      setTitle('');
      setAbout('');
      onOpenChange(false);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  };

  useEffect(() => {
    if (busy || !refused.current) return;
    refused.current = false;
    titleBox.current?.focus();
  }, [busy]);

  // not while it is sent (Cancel, Escape, a press outside): its answer closes it, or keeps the draft
  const close = () => {
    if (sending.current) return;
    setConfirmDiscard(false);
    onOpenChange(false);
  };

  // The description starts as one line and grows with its words; CSS stops it at three, then it scrolls.
  const area = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = area.current;
    if (!el) return;
    el.style.height = 'auto';
    if (el.scrollHeight) el.style.height = `${el.scrollHeight}px`;
  }, [about]);

  const stages = chosen?.stages ?? [];
  const unsaved = about.trim() || (title.trim() && title.trim() !== openedTitle.trim());
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (sending.current) return;
        if (next) onOpenChange(true);
        else if (unsaved) setConfirmDiscard(true);
        else close();
      }}
      title="New task"
      className="new-sheet"
    >
      <form
        className="new-form"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <Field ref={titleBox} label="Title" labelHidden placeholder="Title" value={title} onValueChange={setTitle} disabled={busy} autoFocus {...(long && { error: `At most ${TITLE_MAX} characters` })} />
        <div className="field is-wide is-area new-about">
          <textarea
            ref={area}
            aria-label="Description"
            placeholder="Description"
            rows={1}
            disabled={busy}
            value={about}
            onChange={(e) => setAbout(e.target.value)}
            onKeyDown={(e) => {
              // Enter is a new line here; Cmd or Ctrl+Enter adds the task
              if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                e.preventDefault();
                void submit();
              }
            }}
          />
        </div>
        <div className="new-foot">
          <span className="new-chips">
            <Select look="quiet" labelHidden label="Pipeline" options={pipelines.map((p) => ({ value: p.id, label: p.name }))} value={into} onValueChange={pick} disabled={busy} />
            {!tag && stages.length > 0 && <Select look="quiet" labelHidden label="Stage" options={stages.map((s) => ({ value: s.id, label: s.name }))} value={at} onValueChange={setAt} disabled={busy} />}
            <Select
              look="quiet"
              labelHidden
              label="Owner"
              options={[{ value: NOBODY, label: 'Nobody' }, ...actors.map((a) => ({ value: a.id, label: a.name }))]}
              value={who || NOBODY}
              onValueChange={(v) => setWho(v === NOBODY ? '' : v)}
              disabled={busy}
            />
          </span>
          <Button disabled={busy} onClick={close}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" disabled={!ready} busy={busy}>
            Add
          </Button>
        </div>
      </form>
      <Dialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        alert
        title="Discard this task draft?"
        actions={
          <>
            <Button onClick={() => setConfirmDiscard(false)}>Keep editing</Button>
            <Button onClick={close}>Discard</Button>
          </>
        }
      />
    </Dialog>
  );
}
