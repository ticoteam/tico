import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useRouter, useRouterState } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { flushSync } from 'react-dom';
import { ApiError } from '@/api/client';
import { forgetTask, nameOpenTask, recordVisit } from '@/data';
import { useFileOpen } from '@/features/library/routing';
import { DockSlot } from '@/kit/Dock';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { useCards } from '@/kit/Popover';
import { Viewer } from '@/kit/Viewer';
import { changeWords, closeTask, hearPlaces, keepPlace, openOf, othersListed, watchKeyboard, type Keys, type Steps } from '@/lib';
import { DETAILS } from './model';
import { taskDetailQuery, taskRefQuery } from './queries';
import { loadTask } from './routing';
import { TaskList } from './TaskLists';
import { TaskChat, TaskPage } from './TaskPage';
import { COMMENTS, viewOf, type View } from './shell';
import { TaskHead } from './TaskHead';
import './modal.css';

const NARROW = '(width < 1100px)';

function useNarrow() {
  const [narrow, setNarrow] = useState(() =>
    typeof window.matchMedia === 'function' ? window.matchMedia(NARROW).matches : window.innerWidth < 1100,
  );
  useEffect(() => {
    if (typeof window.matchMedia === 'function') {
      const mq = window.matchMedia(NARROW);
      const sync = () => setNarrow(mq.matches);
      sync();
      mq.addEventListener('change', sync);
      return () => mq.removeEventListener('change', sync);
    }
    const onResize = () => setNarrow(window.innerWidth < 1100);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return narrow;
}

/**
 * A task open over the page you are on (plan: the task modal), whenever the address names one (`?task=`, lib
 * taskAddress): the list it was opened from, the agent's chat on it, and the task. ×, Esc or Back closes it and the page
 * under it is as it was; a file opened from it opens one layer up, and Esc closes that first. Under 1100px the list
 * folds to a tab at the left edge; on a phone Comments and Details are tabs under the task's head and the list pulls up
 * from the bottom.
 */
export function TaskModal() {
  const search = useRouterState({ select: (s) => s.location.search as Record<string, unknown> });
  const open = useMemo(() => openOf(search), [search]);
  const router = useRouter();
  // the library's file viewer over it (a file in the chat): Esc and a press on it close that, not the task
  const fileOpen = useFileOpen();
  // the last task shown stays drawn while the layer closes
  const [last, setLast] = useState(open);
  if (open && open !== last) setLast(open);
  const shown = open ?? last;
  const task = shown?.task ?? '';
  const ref = useQuery({ ...taskRefQuery(task), enabled: !!task });
  const id = ref.data;
  const read = useQuery({ ...taskDetailQuery(id), enabled: false });
  const t = read.data;
  const client = useQueryClient();
  const cards = useCards();

  // the task's first reads (its page, its chat's view) start as it opens
  const words = shown?.words;
  // once per task, with the words it opened with (they change as it is read)
  const warm = useEffectEvent((n: string) => void loadTask(client, n, words?.tab, words?.session));
  useEffect(() => {
    if (task) warm(task);
  }, [task]);

  // each task opened goes to the person's page history, by its own name
  const title = t?.title;
  const visit = open?.task;
  useEffect(() => {
    if (!visit || !title) return;
    const at = setTimeout(() => recordVisit(`/task/${visit}`, title), 400);
    return () => clearTimeout(at);
  }, [visit, title]);
  // its name ends its row in Recent views, keyed by its number whichever way the address names it; a task not found or
  // refused is dropped from them, whether its address failed to read or the read the task's page forces as it opens
  const canonical = t ? String(t.number ?? t.id) : '';
  useEffect(() => {
    if (visit && title && canonical) nameOpenTask(visit, title, canonical);
  }, [visit, title, canonical]);
  const goneErr = (e: unknown) => e instanceof ApiError && (e.status === 403 || e.status === 404);
  const refused = goneErr(ref.error) || goneErr(read.error);
  const missing = !!visit && refused;
  const number = t?.number;
  useEffect(() => {
    if (missing) forgetTask(visit, id, number);
  }, [missing, visit, id, number]);

  // Comments or Details, as the address says (`tab`): a phone shows one of them, switched by a tap on its tab; a
  // computer shows both, Comments beside Details. A page, a file or an email named by the address opens in the preview
  // (TaskPage): on a phone a sheet over Comments, on a computer in Details' place, Comments still beside it.
  // Until the task is read neither is chosen: its column shows it loading, or why it can't (gone, no access).
  const on = t ? viewOf(words?.tab).view : undefined;
  const navigate = useNavigate();
  const pick = (view: View) =>
    void navigate({ to: '.', search: changeWords(({ tab: _t, ask: _a, v: _v, vs: _vs, part: _p, ...rest }) => (view === DETAILS ? { ...rest, tab: DETAILS } : rest)) as never, replace: true });
  // the list pulled up (a phone) or out (a narrow window) for this task: a task picked from it folds it again
  const narrow = useNarrow();
  const canPull = narrow || cards;
  const [upFor, setUpFor] = useState<string | null>(null);
  if (!canPull && upFor !== null) setUpFor(null);
  const listUp = canPull && upFor === task;
  const setListUp = (up: boolean) => setUpFor(up ? task : null);
  // the list over the rest, which is out of reach meanwhile; folded, back to what pulled it out
  const pull = useRef<HTMLButtonElement>(null);
  const listBox = useRef<HTMLElement>(null);
  const foldList = () => {
    flushSync(() => setListUp(false));
    pull.current?.focus();
  };
  useEffect(() => {
    if (listUp) listBox.current?.querySelector<HTMLElement>('.li.is-on, .li-pick')?.focus();
  }, [listUp]);
  const others = useSyncExternalStore(hearPlaces, othersListed);
  // a computer's preview over the whole window (⤢) for this task, while a preview is open
  const [fullFor, setFullFor] = useState<string | null>(null);
  const full = !cards && fullFor === task && !!viewOf(words?.tab).preview;
  if (fullFor && !full) setFullFor(null);
  const [dock, setDock] = useState<HTMLElement | null>(null);

  // the phone's keyboard: the modal sits on a layer of its own, outside the phone's cards, so it rides the keys itself,
  // its bottom (and the toasts' Undo, on its layer) kept above them while something in it is typed in, as the keys or
  // the focus move, its chat kept at its last line (lib keyboard)
  const [box, setBox] = useState<HTMLDivElement | null>(null);
  // the keys up while something under its head is typed in: the head folds to one line, so the message answered stays in
  // sight. The title being renamed is in the head, and would go with it
  const [typing, setTyping] = useState(false);
  useEffect(() => {
    const layer = box?.closest<HTMLElement>('.vw');
    if (!cards || !box || !layer) return;
    let keys: Keys = { kb: 0, top: 0, up: false };
    let blur = 0;
    let frame = 0;
    const update = (panned: boolean) => {
      const field = document.activeElement;
      const typing = keys.up && box.contains(field);
      setTyping(typing && !field?.closest('.th-title'));
      const kb = `${typing ? Math.max(0, keys.kb - keys.top) : 0}px`;
      if (layer.style.getPropertyValue('--kb') === kb) return;
      const settle = keepPlace(box, panned);
      layer.style.setProperty('--kb', kb);
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(settle);
    };
    const stop = watchKeyboard((k, panned) => {
      keys = k;
      update(panned);
    });
    const focusMoved = () => update(false);
    const later = () => {
      clearTimeout(blur);
      blur = window.setTimeout(focusMoved, 50);
    };
    box.addEventListener('focusin', focusMoved);
    box.addEventListener('focusout', later);
    return () => {
      stop();
      clearTimeout(blur);
      cancelAnimationFrame(frame);
      box.removeEventListener('focusin', focusMoved);
      box.removeEventListener('focusout', later);
      layer.style.removeProperty('--kb');
      setTyping(false);
    };
  }, [cards, box]);

  /* Esc, after what sits over or in the task takes its own: another layer (Cmd+K's search, a file opened from it,
     whose Esc closes that), a field that keeps it (a title being edited), the list pulled out over it, a computer's
     preview at full screen (back in place), then in place of Details (back to Details); then the task. */
  const close = (esc?: KeyboardEvent) => {
    if (fileOpen) return;
    if (esc) {
      const layer = box?.closest('.vw');
      // the preview at full screen is the task's own, not another layer
      const other = esc.target instanceof Element ? esc.target.closest('[role="dialog"]:not(.tv-pane),[role="alertdialog"]') : null;
      if (esc.defaultPrevented || !layer || (other && other !== layer)) return;
      if (listUp) return foldList();
      if (full) return setFullFor(null);
      if (!cards && viewOf(words?.tab).preview) return pick(DETAILS);
    }
    closeTask(router as unknown as Steps);
  };
  const fold = <IconButton icon="close" label="Close the list" quiet className="tmd-fold" onClick={foldList} />;
  // covered by the list pulled out, or by the preview over the whole window (⤢): out of reach, so Tab stays in what
  // covers them; the task's own column holds that preview, so only the list covers it
  const under = listUp || undefined;
  const covered = listUp || full || undefined;
  return (
    <Viewer inAddress open={!!open} onClose={close} onClosed={() => setLast(null)} title={title ?? 'Task'} look="sheet">
      {shown ? (
        <DockSlot value={cards ? dock : null}>
          <div ref={setBox} className={['tmd', listUp && 'is-list-up', cards && typing && 'is-typing'].filter(Boolean).join(' ')} data-pane={on}>
            {/* the task's head over both columns: on a phone it carries Comments | Details; on a computer both show */}
            <div className="tmd-panes" inert={covered}>
              <TaskHead t={t} gone={refused} view={on ?? COMMENTS} onView={pick} onClose={() => close()} compact={cards && typing} tabs={cards} />
            </div>
            {cards ? null : (
              <button ref={pull} type="button" className="tmd-tab" aria-label="Show the list" title="Show the list" inert={covered} data-testid={`task-list-open:${shown.task}`} onClick={() => setListUp(true)}>
                <Icon name="list" />
              </button>
            )}
            {/* a press on a row here opens it in place, with this list (router.tsx) */}
            <nav ref={listBox} className="pane nav list tmd-list" aria-label="List" data-list={shown.list ?? ''} data-testid={`task-list:${shown.task}`} inert={(!listUp && full) || undefined}>
              <TaskList list={shown.list} open={shown.task} current={t} end={fold} />
            </nav>
            <aside className="pane side chat chat-2 tmd-chat" aria-label="Comments" inert={covered}>
              {/* no task, no comments: its page beside them says it is gone, or not yours to see */}
              {t || !refused ? <TaskChat task={shown.task} /> : null}
            </aside>
            {/* the task's page is the column itself (its own region), filling it */}
            <div className="tmd-task" inert={under} data-testid={`task-page:${shown.task}`}>
              <TaskPage task={shown.task} tab={shown.words.tab} file={shown.words.file} bare full={full} onFull={(on) => setFullFor(on ? task : null)} />
            </div>
            {cards ? (
              <>
                <div className="tmd-dock" ref={setDock} inert={covered} />
                <button ref={pull} type="button" className="tmd-more" aria-label={others === undefined ? 'The list' : undefined} inert={covered} data-testid={`task-list-open:${shown.task}`} onClick={() => setListUp(true)}>
                  <Icon name="chevdown" className="flip" />
                  {others ? `${others} more` : others === 0 ? 'The list' : '\u00a0'}
                </button>
              </>
            ) : null}
            {listUp ? <button type="button" className="tmd-dim" aria-label="Close the list" tabIndex={-1} onClick={foldList} /> : null}
          </div>
        </DockSlot>
      ) : null}
    </Viewer>
  );
}
