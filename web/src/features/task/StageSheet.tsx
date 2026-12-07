import { useQuery } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { run } from '@/actions';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { Menu, MenuItem } from '@/kit/Menu';
import { toast } from '@/kit/Toast';
import { pipelinesQuery } from '@/features/tasks/routing';
import { MoveToPipeline, ReopenAsk, useMove, useStages } from './Head';
import { failedToast } from './model';
import type { TaskData } from './queries';
import { singleStage, stageSlot, stepsOf } from './shell';

/* The task's crumb and its stage sheet (paradigms v3.2, stage sheet): "Dev › Human QA ▾". The pipeline opens the
   pipeline; the stage opens the sheet, which moves the task anywhere: its stages (Back and Next name theirs), Done and
   Close, Reopen with a reason once done or closed, Unsnooze while snoozed, and another pipeline. A move a stage holds
   for what is missing asks "Move anyway" with a reason (Head's dialog); one that can't be pushed past stays blocked. */

/** "Human QA ▾": the stage slot (or the task's state) opening the stage sheet; in the crumb, and as Details' Stage.
    `target`: the one Tico's flights point at, where both are drawn. */
export function StageButton({ t, target = true }: { t: TaskData; target?: boolean }) {
  const [open, setOpen] = useState(false);
  const slot = stageSlot(t);
  return (
    <>
      <button type="button" className="th-stage" aria-haspopup="dialog" aria-label={`Stage: ${slot}`} data-target={target ? `task-stage:${t.id}` : undefined} onClick={() => setOpen(true)}>
        <span>{slot}</span>
        <Icon name="chevdown" />
      </button>
      {open && <StageSheet t={t} onClose={() => setOpen(false)} />}
    </>
  );
}

/** "Dev › Human QA ▾": the pipeline, then the stage slot (or the task's state) opening the stage sheet. */
export function StageCrumb({ t }: { t: TaskData }) {
  return (
    <span className="th-crumb">
      {t.pipeline?.name && t.pipeline_id ? (
        <Link className="th-pipe" href={`/tasks/${encodeURIComponent(t.pipeline_id)}`}>
          {t.pipeline.name}
        </Link>
      ) : null}
      {t.pipeline?.name && <span className="th-sep" aria-hidden>›</span>}
      <StageButton t={t} />
    </span>
  );
}

/** Where the task stands: once it changes (a move, Done, a reopen, Unsnooze), the sheet has done its job. */
const standing = (t: TaskData) => `${t.status}:${t.stage_id ?? ''}:${t.pipeline_id ?? ''}:${t.snoozed ? 1 : 0}`;

export function StageSheet({ t, onClose }: { t: TaskData; onClose: () => void }) {
  const stages = useStages(t);
  const pipelines = useQuery(pipelinesQuery).data ?? [];
  const others = pipelines.filter((p) => p.id !== t.pipeline_id);
  const { move, dialogs, holding } = useMove(t);
  const [reopening, setReopening] = useState(false);
  const [moving, setMoving] = useState<{ pipeline: string; name: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // A move shows at once, before the server takes it: the sheet stays until it settles, so a refusal can still ask
  // "Move anyway" (or say why) here; once nothing is in flight or asked, a changed place means it is done.
  const [from] = useState(() => standing(t));
  const now = standing(t);
  const settled = !busy && !holding && !reopening && !moving;
  useEffect(() => {
    if (settled && now !== from) onClose();
  }, [settled, now, from, onClose]);
  const open = t.status === 'open';
  const one = singleStage(stages);
  const { back, next } = stepsOf(stages, t);
  const go = async (to: string, name: string) => {
    setBusy(to);
    await move(to, name);
    setBusy(null);
  };
  const unsnooze = async () => {
    setBusy('unsnooze');
    const r = await run('task.snooze', { task: t.id, until: null }, { via: 'click' });
    setBusy(null);
    if (!r.ok) toast(failedToast(r));
  };
  return (
    <>
      <Dialog open onOpenChange={(o) => !o && onClose()} title={t.pipeline?.name ?? 'Stage'} className="stage-sheet">
        {open && !one && (back || next) && (
          <div className="ss-steps">
            {back ? (
              <Button aria-label={`Back to ${back.name}`} disabled={!!busy} onClick={() => void go(back.id, back.name)}>
                ← {back.name}
              </Button>
            ) : (
              <span />
            )}
            {next && (
              <Button aria-label={`Next: ${next.name}`} disabled={!!busy} onClick={() => void go(next.id, next.name)}>
                {next.name} →
              </Button>
            )}
          </div>
        )}
        {open && !one && stages.length > 0 && (
          <ul className="ss-list" aria-label="Stages">
            {stages.map((s) => {
              const on = s.id === t.stage_id;
              return (
                <li key={s.id} className={s.side ? 'is-side' : undefined}>
                  <button type="button" className={on ? 'ss-stage is-on' : 'ss-stage'} aria-current={on ? 'step' : undefined} disabled={on || !!busy} onClick={() => void go(s.id, s.name)}>
                    {on && <Icon name="check" />}
                    <span>{s.name}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        <div className="ss-ends">
          {!open ? (
            <Button variant="primary" onClick={() => setReopening(true)}>
              Reopen
            </Button>
          ) : t.snoozed ? (
            <Button variant="primary" busy={busy === 'unsnooze'} disabled={!!busy} onClick={() => void unsnooze()}>
              Unsnooze
            </Button>
          ) : (
            <>
              <Button busy={busy === 'done'} disabled={!!busy} onClick={() => void go('done', 'Done')}>
                ✓ Done
              </Button>
              <Button busy={busy === 'closed'} disabled={!!busy} onClick={() => void go('closed', 'Closed')}>
                Close
              </Button>
            </>
          )}
        </div>
        {others.length > 0 && (
          <Menu
            trigger={
              <button type="button" className="ss-other">
                Move to another pipeline ›
              </button>
            }
          >
            {others.map((p) => (
              <MenuItem key={p.id} label={p.name} onSelect={() => setMoving({ pipeline: p.id, name: p.name })} />
            ))}
          </Menu>
        )}
      </Dialog>
      {dialogs}
      {reopening && <ReopenAsk t={t} onClose={() => setReopening(false)} />}
      {moving && <MoveToPipeline t={t} to={moving} onClose={() => setMoving(null)} />}
    </>
  );
}
